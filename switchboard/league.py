"""Project-scoped Switchboard League / Tournament Bracket Chart (`sb league`).

Maintains receipt-backed experimental brackets and milestone slots across compactions so agents never rely on
memory to track champions, in-flight runs, delayed/contested observations, shadow scores, or failure nogoods:

- Explicit `[EMPTY]` milestone and bracket slots stay visible until filled by a receipt-backed entry.
- 4-valued Belnap cell states (`T`, `B`, `U`, `F`) with 1-turn observation delay (`delay_obs`, default 1) before
  promoting `U -> B -> T` or rejecting `U -> B -> F`, preventing premature intermediate-checkpoint kills.
- Strict separation between Trusted Champion (`is_champion=1`, `division.trusted_champion_id`) and exploratory or
  vetoed arms; vetoed/delayed `[B]`/`[F]` arms can record shadow scores without overwriting `[T]`.
- Host-verified receipts (`att-*` passing in `attests`, `job-*` in `jobs`, or local `receipt_path` SHA-256) and
  auto-computed paired deltas against the division's Trusted Champion / baseline.
- Bird-revisit + Brine guard: `[F]` nogoods are regime-scoped (`regime_sig` / TLPQ), never permanent tombstones
  unless marked `brine_hard=1`. Shifting `division.current_regime` automatically marks prior-signal `[F]` arms
  from older regimes as `SCOUT_ELIGIBLE@<new_regime>` for bounded re-probe, while brine rules block blind repeats
  inside the same regime and protect `[T]`.
"""
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import threading
import time

from .store import epoch, iso_from_epoch, new_id, now

SCHEMA_VERSION = "sb_league_v1"
BELNAP_STATES = ("T", "B", "U", "F")
DIVISION_KINDS = ("bracket", "milestone")
DIRECTIONS = ("min", "max")
ENV_MODES = ("closed", "high_info", "open_fog")
POCKET_STATUSES = ("ACTIVE", "UNPORTED_CARRYOVER", "MERGED_INTO_CANDIDATE", "FALSIFIED")
SLUG_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DEFAULT_TELESCOPE_OFFSETS = (1, 3, 5, 12)
DEFAULT_PLANK_SCALE = 0.01  # 1/100th of a Bird step; hard invariant: strictly < 0.1x Bird step, Fleas never walk
MAX_FLEA_PLANK_SCALE = 0.1
FLEA_POLARITIES = ("nogood_W+", "greedy_W-")
FLEA_OUTCOMES = ("pending", "good_spawn_ant", "inverse_brine", "brine_assumption")

ADVISORY_SCHEMA = "sb_league_advisory_v1"
ADVISORY_NUDGES_SCHEMA = "league_nudges_v1"
ADVISORY_MAX_SURFACED = 2
ADVISORY_TUPLE_MIN = 3
ADVISORY_TUPLE_MAX = 5
ADVISORY_MAX_PAYLOAD_BYTES = 16384
ADVISORY_MAX_TRACES = 16
ADVISORY_CATEGORIES = ("plausible_chain", "plausible_missed_gold", "plausible_nogood")
ADVISORY_CATEGORY_ALIASES = {
    "chain": "plausible_chain",
    "scout": "plausible_chain",
    "candidate": "plausible_chain",
    "parity_check": "plausible_chain",
    "parity": "plausible_chain",
    "missed_gold": "plausible_missed_gold",
    "missed_win": "plausible_missed_gold",
    "gold": "plausible_missed_gold",
    "nogood": "plausible_nogood",
    "soft_nogood": "plausible_nogood",
    "plausible_no_good": "plausible_nogood",
}
VERIFICATION_SCOPES = ("parity_only", "priced_promotion", "general")
WATCH_REF_ROLES = ("", "reference", "baseline", "candidate")
ADVISORY_COVERAGE_ACTIONS = ("", "new_probe", "watch_existing", "seek_independent_source")
VERIFICATION_SCOPE_ALIASES = {
    "parity": "parity_only",
    "correctness_parity": "parity_only",
    "raw_parity": "parity_only",
    "roundtrip": "parity_only",
    "priced": "priced_promotion",
    "priced_win": "priced_promotion",
    "promotion": "priced_promotion",
    "advisory_general": "general",
}
ADVISORY_STATUSES = ("OPEN", "ACCEPTED_FOR_REVIEW", "DEFERRED", "SUPERSEDED")
ADVISORY_FORBIDDEN_KEYS = frozenset({
    "raw_bytes", "raw_data", "file_bytes", "base64_blob", "binary", "blob",
    "argv", "cmd", "command", "shell", "auto_launch", "launch", "publish_cmd",
    "publish", "spend_usd", "budget_usd", "veto", "hard_block", "force_execute",
})
ADVISORY_BOUNDARIES = {
    "advisory_only": True,
    "max_surfaced": ADVISORY_MAX_SURFACED,
    "tuple_arity_range": [ADVISORY_TUPLE_MIN, ADVISORY_TUPLE_MAX],
    "auto_launch": False,
    "veto": False,
    "spend": False,
    "publication": False,
    "raw_data_transfer": False,
}
ADVISORY_NO_SIDE_EFFECTS = {
    "auto_launch": False,
    "veto": False,
    "spend": False,
    "publication": False,
    "raw_data_transfer": False,
}

# #1801 + #1822 Scoped additive project-local owner-only attention escalation ("tattle" + decision-reversal cues).
TATTLE_SCHEMA = "sb_league_tattle_v1"
TATTLE_TRIGGERS = (
    "verified_material_contradiction",
    "unreviewed_high_surprise",
    "stale_accepted_no_followthrough",
    "decision_reversal_cue",
    "both_choices_invalid_reframe",
)
DECISION_REVERSAL_SURFACES = (
    "value_reversal",
    "cheap_probe_dominates",
    "brine_boundary",
    "parity_or_decode_failure",
    "scale_or_shortlist_miss",
    "budget_or_cost_flip",
    "scope_or_boundary_failure",
)
TATTLE_OWNER_CHOICES = ("review", "keep", "defer")
TATTLE_STATUSES = ("OPEN", "REVIEW", "KEEP", "DEFER", "DISMISSED", "IGNORED", "EXPIRED")
# Explicitly labeled as helper-proposed defaults (NOT fixed owner thresholds; all inspectable & overridable per project).
TATTLE_HELPER_DEFAULTS = {
    "policy_origin": "helper_proposed_defaults",
    "fixed_owner_thresholds": False,
    "tattle_enabled": False,
    "tattle_decision_reversal_enabled": False,  # #1822 opt-in default OFF for all projects
    "tattle_value_info_lo": None,               # owner/policy must supply explicit valuation band (zero fabricated bounds)
    "tattle_value_info_hi": None,
    "tattle_value_info_unit": "",
    "tattle_grace_minutes": 120.0,
    "tattle_include_stale_accepted": False,  # FA-5 default: lead accept/defer/close suppresses tattle
    "tattle_stale_accepted_minutes": 240.0,
    "tattle_cooldown_minutes": 360.0,
    "tattle_max_active": 1,                  # FA-6 default: <=1 unacked owner ping cap across hub restarts
    "tattle_min_confidence": 0.80,
    "tattle_materiality_floor": 1.0,         # FA-3 default: explicit numeric materiality floor (>0; overridable)
    "tattle_source_max_age_hours": 72.0,
    "tattle_defer_cooldown_hours": 24.0,
}
TATTLE_BOUNDARIES = {
    "owner_only_inbox": True,
    "review_only": True,
    "permission_to_act": False,
    "automatic_override": False,
    "non_blocking": True,
    "pause_dispatch": False,
    "auto_action": False,
    "auto_launch": False,
    "veto": False,
    "spend": False,
    "publication": False,
    "external_messaging": False,
    "cross_project_data": False,
    "prose_probability_or_surprise_parsing": False,
    "agent_dismissal_blocked": True,
    "permanent_content_addressed_dedupe": True,
    "decision_reversal_surfaces": list(DECISION_REVERSAL_SURFACES),
    "fa_guards": [
        "FA-1:numeric_net_paid_and_index_overhead_gt_0",
        "FA-2:belnap_T_distinct_receipts_numeric_costs",
        "FA-3:paid_delta_above_materiality_floor",
        "FA-4:strictly_beats_active_global_division_incumbent",
        "FA-5:lead_custody_grace_elapsed_no_lead_disposition",
        "FA-6:permanent_content_addressed_dedupe_and_le1_unacked_cap",
        "FA-7:read_only_owner_inbox_attention_ping_only",
    ],
    "dr_guards": [
        "DR-1:policy_supplied_value_band_same_unit_uncertainty_robust_reversal",
        "DR-2:both_choices_invalid_distinct_reframe_cue_no_auto_override",
        "DR-3:review_only_strictly_separated_from_permission_to_act",
    ],
    "owner_choices": list(TATTLE_OWNER_CHOICES),
}
TATTLE_NO_SIDE_EFFECTS = {
    "review_only": True,
    "permission_to_act": False,
    "automatic_override": False,
    "auto_action": False,
    "auto_launch": False,
    "veto": False,
    "spend": False,
    "publication": False,
    "external_messaging": False,
    "cross_project_data": False,
}

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS league_divisions (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  slug TEXT NOT NULL,
  title TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'bracket',
  primary_metric TEXT NOT NULL DEFAULT '',
  direction TEXT NOT NULL DEFAULT 'min',
  gate_spec TEXT NOT NULL DEFAULT '',
  target_value REAL,
  delay_obs INTEGER NOT NULL DEFAULT 1,
  current_regime TEXT NOT NULL DEFAULT '',
  baseline_entry_id TEXT NOT NULL DEFAULT '',
  trusted_champion_id TEXT NOT NULL DEFAULT '',
  metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, slug)
);
CREATE INDEX IF NOT EXISTS league_divisions_proj ON league_divisions(project, kind, slug);

CREATE TABLE IF NOT EXISTS league_entries (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  name TEXT NOT NULL,
  belnap TEXT NOT NULL DEFAULT 'U',
  is_champion INTEGER NOT NULL DEFAULT 0,
  pending_action TEXT NOT NULL DEFAULT '',
  obs_count INTEGER NOT NULL DEFAULT 0,
  delay_until_obs INTEGER NOT NULL DEFAULT 0,
  primary_value REAL,
  delta_vs_champion REAL,
  secondary_json TEXT NOT NULL DEFAULT '{}',
  shadow_json TEXT NOT NULL DEFAULT '{}',
  receipt_path TEXT NOT NULL DEFAULT '',
  receipt_sha256 TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  attest_id TEXT NOT NULL DEFAULT '',
  regime TEXT NOT NULL DEFAULT '',
  prior_signal INTEGER NOT NULL DEFAULT 0,
  scout_status TEXT NOT NULL DEFAULT '',
  scout_regime TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, division, name)
);
CREATE INDEX IF NOT EXISTS league_entries_proj_div ON league_entries(project, division, belnap);

CREATE TABLE IF NOT EXISTS league_nogoods (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '*',
  entry_id TEXT NOT NULL DEFAULT '',
  rule TEXT NOT NULL,
  match_pattern TEXT NOT NULL DEFAULT '',
  regime_scope TEXT NOT NULL DEFAULT '',
  brine_hard INTEGER NOT NULL DEFAULT 0,
  evidence TEXT NOT NULL DEFAULT '',
  active INTEGER NOT NULL DEFAULT 1,
  retired_reason TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS league_nogoods_proj_active ON league_nogoods(project, active, division);

CREATE TABLE IF NOT EXISTS league_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '',
  entry_id TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  from_state TEXT NOT NULL DEFAULT '',
  to_state TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  detail_json TEXT NOT NULL DEFAULT '{}',
  at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS league_events_proj_at ON league_events(project, id);

CREATE TABLE IF NOT EXISTS league_bird_dispatches (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  entry_id TEXT NOT NULL,
  target_milestone TEXT NOT NULL DEFAULT '',
  regime TEXT NOT NULL DEFAULT '',
  gain REAL,
  noise_floor REAL NOT NULL DEFAULT 0.0,
  min_gain REAL NOT NULL DEFAULT 0.0,
  min_snr REAL NOT NULL DEFAULT 2.0,
  snr REAL,
  gate_reason TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'dispatched',
  offsets_json TEXT NOT NULL DEFAULT '[1,3,5,12]',
  plank_scale REAL NOT NULL DEFAULT 0.01,
  fleas_json TEXT NOT NULL DEFAULT '[]',
  ants_json TEXT NOT NULL DEFAULT '[]',
  seam_planks_json TEXT NOT NULL DEFAULT '[]',
  inverse_brine_json TEXT NOT NULL DEFAULT '[]',
  brine_nogoods_json TEXT NOT NULL DEFAULT '[]',
  claimed_branches_json TEXT NOT NULL DEFAULT '[]',
  actor TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS league_bird_dispatches_proj ON league_bird_dispatches(project, division, status);

CREATE TABLE IF NOT EXISTS league_loop_config (
  project TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 1,
  closed_game_mode INTEGER NOT NULL DEFAULT 1,
  high_leverage_divisions_json TEXT NOT NULL DEFAULT '[]',
  fast_lane_rule TEXT NOT NULL DEFAULT '',
  side_lane_max_minutes REAL NOT NULL DEFAULT 15.0,
  side_lane_patterns_json TEXT NOT NULL DEFAULT '["micro","polish","local_polish"]',
  require_closeout INTEGER NOT NULL DEFAULT 1,
  invariants_json TEXT NOT NULL DEFAULT '[]',
  actor TEXT NOT NULL DEFAULT 'owner',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS league_job_closeouts (
  job_id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'skipped',
  note TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  closed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS league_job_closeouts_proj ON league_job_closeouts(project, closed_at);

CREATE TABLE IF NOT EXISTS league_pokes (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '*',
  kind TEXT NOT NULL,
  poke_key TEXT NOT NULL,
  severity TEXT NOT NULL DEFAULT 'info',
  summary TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  notify_owner INTEGER NOT NULL DEFAULT 0,
  target_agent TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  delivered_at TEXT NOT NULL DEFAULT '',
  acked_at TEXT NOT NULL DEFAULT '',
  acked_by TEXT NOT NULL DEFAULT '',
  ack_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS league_pokes_proj ON league_pokes(project, created_at);
CREATE INDEX IF NOT EXISTS league_pokes_pending ON league_pokes(delivered_at, project);
CREATE INDEX IF NOT EXISTS league_pokes_key ON league_pokes(project, poke_key, created_at);

CREATE TABLE IF NOT EXISTS league_poker_watches (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  job_id TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '*',
  next_action TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  fired_at TEXT NOT NULL DEFAULT '',
  UNIQUE(project, job_id)
);
CREATE INDEX IF NOT EXISTS league_poker_watches_open ON league_poker_watches(project, fired_at);

CREATE TABLE IF NOT EXISTS league_pockets (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '*',
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'ACTIVE',
  base_ref TEXT NOT NULL DEFAULT '',
  expected_gain TEXT NOT NULL DEFAULT '',
  receipt_path TEXT NOT NULL DEFAULT '',
  receipt_sha256 TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  attest_id TEXT NOT NULL DEFAULT '',
  entry_id TEXT NOT NULL DEFAULT '',
  merged_into TEXT NOT NULL DEFAULT '',
  falsified_reason TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, name)
);
CREATE INDEX IF NOT EXISTS league_pockets_proj_st ON league_pockets(project, status, division);

CREATE TABLE IF NOT EXISTS league_index_snapshots (
  scope TEXT PRIMARY KEY,
  content_sha256 TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  file_path TEXT NOT NULL DEFAULT '',
  prev_sha256 TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS league_publish_events (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL,
  entry_id TEXT NOT NULL,
  entry_name TEXT NOT NULL,
  attest_id TEXT NOT NULL DEFAULT '',
  receipt_path TEXT NOT NULL DEFAULT '',
  receipt_sha256 TEXT NOT NULL DEFAULT '',
  chain_task_id INTEGER,
  status TEXT NOT NULL DEFAULT 'ready',
  hook_cmd TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS league_publish_proj ON league_publish_events(project, created_at);

CREATE TABLE IF NOT EXISTS league_advisories (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '*',
  category TEXT NOT NULL DEFAULT 'plausible_chain',
  title TEXT NOT NULL,
  tuple_json TEXT NOT NULL,
  tuple_arity INTEGER NOT NULL,
  rationale TEXT NOT NULL,
  traces_json TEXT NOT NULL DEFAULT '[]',
  confidence REAL,
  priority INTEGER NOT NULL DEFAULT 50,
  regime TEXT NOT NULL DEFAULT '',
  rule_id TEXT NOT NULL DEFAULT '',
  batch_id TEXT NOT NULL DEFAULT '',
  external_id TEXT NOT NULL DEFAULT '',
  family TEXT NOT NULL DEFAULT '',
  next_check TEXT NOT NULL DEFAULT '',
  stop_if TEXT NOT NULL DEFAULT '',
  price_note TEXT NOT NULL DEFAULT '',
  verification_scope TEXT NOT NULL DEFAULT 'general',
  expires_on TEXT NOT NULL DEFAULT '',
  as_of TEXT NOT NULL DEFAULT '',
  scope_label TEXT NOT NULL DEFAULT '',
  decision_meta_json TEXT NOT NULL DEFAULT '{}',
  dedupe_key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'OPEN',
  decision_by TEXT NOT NULL DEFAULT '',
  decision_at TEXT NOT NULL DEFAULT '',
  decision_note TEXT NOT NULL DEFAULT '',
  deferred_until TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS league_advisories_proj_st ON league_advisories(project, status, priority, updated_at);
CREATE INDEX IF NOT EXISTS league_advisories_dedupe ON league_advisories(project, dedupe_key);

CREATE TABLE IF NOT EXISTS league_tattles (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  division TEXT NOT NULL DEFAULT '*',
  trigger_kind TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  advisory_id TEXT NOT NULL DEFAULT '',
  target_id TEXT NOT NULL DEFAULT '',
  witness_ref TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  summary TEXT NOT NULL,
  consequence TEXT NOT NULL DEFAULT '',
  cost_summary_json TEXT NOT NULL DEFAULT '{}',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  cue_json TEXT NOT NULL DEFAULT '{}',
  decision_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'OPEN',
  owner_choice TEXT NOT NULL DEFAULT '',
  owner_note TEXT NOT NULL DEFAULT '',
  decided_by TEXT NOT NULL DEFAULT '',
  decided_at TEXT NOT NULL DEFAULT '',
  cooldown_until TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project, fingerprint)
);
CREATE INDEX IF NOT EXISTS league_tattles_proj_st ON league_tattles(project, status, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS league_tattles_proj_fp_uniq ON league_tattles(project, fingerprint);
CREATE INDEX IF NOT EXISTS league_tattles_dec ON league_tattles(decision_id);
"""


def ensure_schema(store):
    """Idempotently create Switchboard league tables and additive M85/Host-Poker/M92 columns on `store` (once per Store, thread-safe)."""
    if getattr(store, "_league_schema_ready", False):
        return
    with _LOCK:
        if getattr(store, "_league_schema_ready", False):
            return
        with store.lock:
            store.db.executescript(SCHEMA)
            bcols = {r[1] for r in store.db.execute("PRAGMA table_info(league_bird_dispatches)").fetchall()}
            for col, decl in (
                ("plank_scale", "REAL NOT NULL DEFAULT 0.01"),
                ("seam_planks_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("inverse_brine_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("claimed_branches_json", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if col not in bcols:
                    store.db.execute(f"ALTER TABLE league_bird_dispatches ADD COLUMN {col} {decl}")
            lcols = {r[1] for r in store.db.execute("PRAGMA table_info(league_loop_config)").fetchall()}
            for col, decl in (
                ("poker_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("poker_stale_minutes", "REAL NOT NULL DEFAULT 45.0"),
                ("poker_cooldown_minutes", "REAL NOT NULL DEFAULT 30.0"),
                ("ratchet_pct", "REAL NOT NULL DEFAULT 1.5"),
                ("sutton_plateau_runs", "INTEGER NOT NULL DEFAULT 2"),
                ("sutton_min_gain_pct", "REAL NOT NULL DEFAULT 0.1"),
                ("notify_owner_on_sutton", "INTEGER NOT NULL DEFAULT 1"),
                ("env_mode", "TEXT NOT NULL DEFAULT 'closed'"),
                ("corridor_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("noah_ark_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("noah_ark_base_minutes", "REAL NOT NULL DEFAULT 180.0"),
                ("noah_ark_valley_minutes", "REAL NOT NULL DEFAULT 75.0"),
                ("noah_ark_eta_floor", "REAL NOT NULL DEFAULT 0.50"),
                ("noah_ark_last_eta_hyp", "REAL"),
                ("noah_ark_dove_fuel_cap", "TEXT NOT NULL DEFAULT '15m_or_1x_plank'"),
                ("checkin_minutes", "REAL NOT NULL DEFAULT 0.0"),
                ("telescope_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("telescope_min_pct", "REAL NOT NULL DEFAULT 1.0"),
                ("telescope_base_pct", "REAL NOT NULL DEFAULT 1.5"),
                ("telescope_max_pct", "REAL NOT NULL DEFAULT 3.5"),
                ("telescope_window_pct", "REAL NOT NULL DEFAULT 1.5"),
                ("telescope_regime", "TEXT NOT NULL DEFAULT 'nominal'"),
                ("telescope_reason", "TEXT NOT NULL DEFAULT ''"),
                ("telescope_updated_at", "TEXT NOT NULL DEFAULT ''"),
                ("strict_monotonic_promote", "INTEGER NOT NULL DEFAULT 0"),
                ("require_attest_promote", "INTEGER NOT NULL DEFAULT 0"),
                ("max_err_ceiling", "REAL"),
                ("sutton_regime_gate", "INTEGER NOT NULL DEFAULT 0"),
                ("private_hold_until", "TEXT NOT NULL DEFAULT ''"),
                ("zero_hutter_guard", "INTEGER NOT NULL DEFAULT 0"),
                ("host_auto_ingest", "INTEGER NOT NULL DEFAULT 0"),
                ("publish_allow_public", "INTEGER NOT NULL DEFAULT 0"),
                ("publish_hook_cmd", "TEXT NOT NULL DEFAULT ''"),
                ("publish_hook_pool", "TEXT NOT NULL DEFAULT 'devbox_cpu'"),
                ("publish_hook_cwd", "TEXT NOT NULL DEFAULT ''"),
                ("signal_only_inbox", "INTEGER NOT NULL DEFAULT 0"),
                ("digest_minutes", "REAL NOT NULL DEFAULT 0.0"),
                ("last_digest_at", "TEXT NOT NULL DEFAULT ''"),
                ("last_corridor_sig", "TEXT NOT NULL DEFAULT ''"),
                ("shortlist_scale_advisory", "INTEGER NOT NULL DEFAULT 0"),
                ("tattle_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("tattle_decision_reversal_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("tattle_value_info_lo", "REAL"),
                ("tattle_value_info_hi", "REAL"),
                ("tattle_value_info_unit", "TEXT NOT NULL DEFAULT ''"),
                ("tattle_grace_minutes", "REAL NOT NULL DEFAULT 120.0"),
                ("tattle_include_stale_accepted", "INTEGER NOT NULL DEFAULT 0"),
                ("tattle_stale_accepted_minutes", "REAL NOT NULL DEFAULT 240.0"),
                ("tattle_cooldown_minutes", "REAL NOT NULL DEFAULT 360.0"),
                ("tattle_max_active", "INTEGER NOT NULL DEFAULT 1"),
                ("tattle_min_confidence", "REAL NOT NULL DEFAULT 0.80"),
                ("tattle_materiality_floor", "REAL NOT NULL DEFAULT 1.0"),
            ):
                if col not in lcols:
                    store.db.execute(f"ALTER TABLE league_loop_config ADD COLUMN {col} {decl}")
            tcols = {r[1] for r in store.db.execute("PRAGMA table_info(league_tattles)").fetchall()}
            if "cue_json" not in tcols:
                store.db.execute("ALTER TABLE league_tattles ADD COLUMN cue_json TEXT NOT NULL DEFAULT '{}'")
            pcols = {r[1] for r in store.db.execute("PRAGMA table_info(league_pockets)").fetchall()}
            if "tags_json" not in pcols:
                store.db.execute("ALTER TABLE league_pockets ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'")
            wcols = {r[1] for r in store.db.execute("PRAGMA table_info(league_poker_watches)").fetchall()}
            for col, decl in (
                ("verification_scope", "TEXT NOT NULL DEFAULT 'general'"),
                ("input_key", "TEXT NOT NULL DEFAULT ''"),
                ("harness_key", "TEXT NOT NULL DEFAULT ''"),
                ("ref_role", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col not in wcols:
                    store.db.execute(f"ALTER TABLE league_poker_watches ADD COLUMN {col} {decl}")
            acols = {r[1] for r in store.db.execute("PRAGMA table_info(league_advisories)").fetchall()}
            for col, decl in (
                ("external_id", "TEXT NOT NULL DEFAULT ''"),
                ("family", "TEXT NOT NULL DEFAULT ''"),
                ("next_check", "TEXT NOT NULL DEFAULT ''"),
                ("stop_if", "TEXT NOT NULL DEFAULT ''"),
                ("price_note", "TEXT NOT NULL DEFAULT ''"),
                ("verification_scope", "TEXT NOT NULL DEFAULT 'general'"),
                ("expires_on", "TEXT NOT NULL DEFAULT ''"),
                ("as_of", "TEXT NOT NULL DEFAULT ''"),
                ("scope_label", "TEXT NOT NULL DEFAULT ''"),
                ("decision_meta_json", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if col not in acols:
                    store.db.execute(f"ALTER TABLE league_advisories ADD COLUMN {col} {decl}")
            store._league_schema_ready = True


def _norm_tags(raw):
    """Normalize explicit structural tags (list or comma-separated string) into sorted unique lowercase tokens."""
    if not raw:
        return []
    items = raw.split(",") if isinstance(raw, str) else raw
    out = []
    seen = set()
    for x in items or ():
        t = re.sub(r"[^a-z0-9_.:/-]+", "", str(x).strip().lower())[:64]
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:24]


def _norm_slug(slug, label="division"):
    s = (slug or "").strip()
    if not SLUG_RX.match(s):
        raise ValueError(f"{label} must match [A-Za-z0-9][A-Za-z0-9_.-]{{0,63}} (got {slug!r})")
    return s


def _norm_float(v, label="value"):
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be numeric (got {v!r})")
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError(f"{label} must be finite")
    return f


def _json_loads(raw, default):
    if isinstance(raw, (dict, list)):
        return raw
    try:
        v = json.loads(raw or "")
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _verify_receipt_links(store, *, receipt_path="", receipt_sha256="", job_id="", attest_id="", secondary=None):
    """Host-verify optional receipt file SHA-256, job record, and passing attest receipt (fail-closed)."""
    rp = (receipt_path or "").strip()
    rsha = (receipt_sha256 or "").strip().lower()
    jid = (job_id or "").strip()
    aid = (attest_id or "").strip()
    sec = dict(secondary or {})

    if rsha and not re.fullmatch(r"[0-9a-f]{8,64}", rsha):
        raise ValueError(f"receipt_sha256 must be 8..64 hex chars (got {receipt_sha256!r})")

    if rp and os.path.isfile(rp):
        actual = _sha256_file(rp)
        if rsha and not actual.startswith(rsha):
            # Allow JSON receipts whose embedded `receipt_sha256` (canonical payload hash) matches `rsha`,
            # while still recording the true on-disk file SHA-256 for integrity verification.
            embedded_ok = False
            try:
                with open(rp, "r", encoding="utf-8") as _rf:
                    _robj = json.load(_rf)
                if isinstance(_robj, dict) and str(_robj.get("receipt_sha256") or "").lower().startswith(rsha):
                    embedded_ok = True
                    sec["embedded_receipt_sha256"] = str(_robj["receipt_sha256"]).lower()
            except (OSError, ValueError):
                pass
            if not embedded_ok:
                raise ValueError(f"RECEIPT_SHA_MISMATCH: {rp} has sha256={actual[:16]}, expected prefix {rsha}")
        rsha = actual

    if aid:
        row = store.one("SELECT id, ok, claim, at FROM attests WHERE id=?", (aid,))
        if not row:
            raise ValueError(f"UNKNOWN_ATTEST: attest receipt {aid!r} not found in Switchboard")
        if not row["ok"]:
            raise ValueError(f"FAILED_ATTEST: attest receipt {aid!r} did not pass (ok=0)")
        sec.setdefault("attest_at", row["at"])

    if jid:
        jrow = store.one(
            "SELECT id, state, host, exit_code, started_at, finished_at, cwd FROM jobs WHERE id=?",
            (jid,),
        )
        if not jrow:
            raise ValueError(f"UNKNOWN_JOB: job {jid!r} not found in Switchboard")
        sec.setdefault("job_state", jrow["state"])
        if jrow.get("host"):
            sec.setdefault("job_host", jrow["host"])
        if jrow.get("exit_code") is not None:
            sec.setdefault("job_exit_code", jrow["exit_code"])

    return rp, rsha, jid, aid, sec


# ---------- Deterministic Host Guards (Leak Guard, Embargo Hold, Sutton Gate, Fail-Closed Monotonic Promote) ----------
_HUTTER_SAFE_NEGATIONS_RX = re.compile(
    r"(?:"
    r"zero[_ -]?leak(?:[_ -]?(?:hits?|guard))?"
    r"|forbidden_track_hits\s*[:=]\s*0\b"
    r")",
    re.I,
)
_HUTTER_LEAK_RX = re.compile(
    os.environ.get("SB_LEAGUE_DENY_REGEX") or r"\b(EMBARGOED_TRACK_TOKEN|CONFIDENTIAL_BENCH_TOKEN)\b",
    re.I,
)
_PRIVATE_HOLD_PUSH_RX = re.compile(
    r"(?:"
    r"\bgit\s+(?:-\S+\s+)*push\b"
    r"|\bgh\s+(?:pr\s+create|release\s+create|repo\s+create)\b"
    r"|\b(?:hf|huggingface-cli)\s+upload\b"
    r"|\b(?:twine|poetry)\s+(?:upload|publish)\b"
    r"|\b(?:cargo|npm)\s+publish\b"
    r")",
    re.I,
)
_PRIVATE_HOLD_HELD_ASSETS_RX = re.compile(
    os.environ.get("SB_PRIVATE_HOLD_REGEX")
    or r"(?:scratch/private|private[_-]hold|embargoed[_-]assets|unpublished[_-]private)",
    re.I,
)
_HOME_PATH_LEAK_RX = re.compile(r"(?:/home/[A-Za-z0-9._-]+/|/Users/[A-Za-z0-9._-]+/)")
_ERR_KEYS = ("err", "max_err", "max_abs_err", "rel_err", "parity_err", "l_inf_err")
_SPEEDUP_KEYS = ("geo_speedup_x", "speedup_x", "speedup")
_FAIL_VERDICTS = frozenset({"FAIL", "FAILED", "REJECT", "REJECTED", "FALSIFIED", "ERROR", "BLOCKED"})


def _scan_hutter_text(text):
    if not text:
        return []
    cleaned = _HUTTER_SAFE_NEGATIONS_RX.sub(" ", str(text))
    return sorted({m.group(1).lower() for m in _HUTTER_LEAK_RX.finditer(cleaned)})


def check_zero_hutter_leak(store, project, *, texts=(), receipt_path="", cfg=None, raise_on_fail=True):
    """Fail-closed zero-Hutter-leak guard when `zero_hutter_guard=1` on `project`."""
    if not project:
        return {"enabled": False, "ok": True, "hits": []}
    cfg = cfg or get_loop_config(store, project)
    if not cfg.get("zero_hutter_guard"):
        return {"enabled": False, "ok": True, "hits": []}
    hits = set()
    for t in (texts or ()):
        if t:
            hits.update(_scan_hutter_text(t))
    rp = (receipt_path or "").strip()
    if rp and os.path.isfile(rp):
        try:
            with open(rp, "r", encoding="utf-8", errors="replace") as f:
                hits.update(_scan_hutter_text(f.read(512 * 1024)))
        except OSError:
            pass
    hit_list = sorted(hits)
    res = {"enabled": True, "ok": not hit_list, "hits": hit_list}
    if hit_list and raise_on_fail:
        raise ValueError(
            f"ZERO_HUTTER_LEAK_BLOCK: project {project!r} enforces zero_hutter_guard; "
            f"forbidden track token(s) detected: {', '.join(hit_list)}"
        )
    return res


def check_home_path_leak(*, texts=(), file_paths=(), raise_on_fail=True):
    """Fail-closed scanner blocking `/home/<user>/` or `/Users/<user>/` leaks in public publish artifacts."""
    hits = set()
    for t in (texts or ()):
        if t:
            for m in _HOME_PATH_LEAK_RX.finditer(str(t)):
                hits.add(m.group(0))
    for fp in (file_paths or ()):
        p = (fp or "").strip()
        if p and os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for m in _HOME_PATH_LEAK_RX.finditer(f.read(512 * 1024)):
                        hits.add(f"{os.path.basename(p)}:{m.group(0)}")
            except OSError:
                pass
    hit_list = sorted(hits)[:12]
    res = {"ok": not hit_list, "hits": hit_list}
    if hit_list and raise_on_fail:
        raise ValueError(f"HOME_PATH_LEAK_BLOCK: home path leak detected in public artifact(s): {', '.join(hit_list)}")
    return res


def _scan_held_private_assets(texts=(), file_paths=()):
    hits = set()
    for t in (texts or ()):
        if t:
            for m in _PRIVATE_HOLD_HELD_ASSETS_RX.finditer(str(t)):
                hits.add(m.group(0).lower())
    for fp in (file_paths or ()):
        p = (fp or "").strip()
        if p:
            for m in _PRIVATE_HOLD_HELD_ASSETS_RX.finditer(p):
                hits.add(m.group(0).lower())
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        for m in _PRIVATE_HOLD_HELD_ASSETS_RX.finditer(f.read(512 * 1024)):
                            hits.add(m.group(0).lower())
                except OSError:
                    pass
    return sorted(hits)


def _git_outgoing_files(repo_path):
    """Return list of changed/staged/unpushed relative file paths in a local git repo (empty if not a git repo)."""
    rp = (repo_path or "").strip()
    if not rp or not os.path.isdir(rp):
        return []
    if not os.path.exists(os.path.join(rp, ".git")):
        return []
    files = set()
    for git_args in (
        ["git", "-C", rp, "status", "--porcelain", "-uall"],
        ["git", "-C", rp, "diff", "--name-only", "@{u}..HEAD"],
    ):
        try:
            cp = subprocess.run(git_args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
            if cp.returncode == 0:
                for ln in (cp.stdout or "").splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    if git_args[3] == "status":
                        # porcelain format: XY path (or XY old -> new)
                        part = ln[3:].strip() if len(ln) > 3 else ""
                        if " -> " in part:
                            part = part.split(" -> ", 1)[1].strip()
                        if part:
                            files.add(part.strip('"'))
                    else:
                        files.add(ln)
        except (OSError, subprocess.SubprocessError):
            pass
    return sorted(files)


def check_private_hold(store, project, *, name="", argv=(), cwd="", attest_id="", receipt_path="",
                       receipt_obj=None, now_s=None, allow_override=False, is_privileged=False,
                       host_triggered=False, cfg=None, raise_on_fail=True):
    """Fail-closed Jan-7 private-hold guard.

    - Always blocks pushing/publishing ANY held private asset matching `SB_PRIVATE_HOLD_REGEX`
      (`scratch/private`, `private_hold`, `embargoed_assets`, etc.) — fail closed.
    - When `publish_allow_public=False` (default): blocks ALL external push/publish commands & public_release receipts.
    - When `publish_allow_public=True`: ALLOWS clean public Atlas stack/HF publishes ONLY when:
      (1) zero held private assets in argv/cwd/name/receipt/git-outgoing files,
      (2) zero home-path leaks in receipt/public artifact, AND
      (3) passing `sb attest` (`ok=1`) is attached (or launched by Switchboard's `host_ingest_receipt` publish hook).
    """
    if not project:
        return {"enabled": False, "active": False, "ok": True, "reasons": []}
    cfg = cfg or get_loop_config(store, project)
    hold_until = (cfg.get("private_hold_until") or "").strip()
    if not hold_until:
        return {"enabled": False, "active": False, "ok": True, "reasons": []}
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() if now_s is None else float(now_s)))
    if today > hold_until[:10]:
        return {"enabled": True, "active": False, "hold_until": hold_until, "ok": True, "reasons": []}

    cmd_str = " ".join(str(a) for a in (argv or ()))
    push_m = _PRIVATE_HOLD_PUSH_RX.search(cmd_str) if cmd_str else None
    is_pub_receipt = isinstance(receipt_obj, dict) and (
        receipt_obj.get("pushed") is True or receipt_obj.get("public_release") is True
    )
    if not push_m and not is_pub_receipt:
        return {"enabled": True, "active": True, "hold_until": hold_until, "ok": True, "reasons": []}

    allow_pub = bool(cfg.get("publish_allow_public"))
    reasons = []
    held_hit = False

    if not allow_pub:
        if push_m:
            reasons.append(f"blocked external publish/push command ({push_m.group(0).strip()!r}) during private hold until {hold_until}")
        if isinstance(receipt_obj, dict) and receipt_obj.get("pushed") is True:
            reasons.append(f"receipt asserts pushed=true during private hold until {hold_until}")
        if isinstance(receipt_obj, dict) and receipt_obj.get("public_release") is True:
            reasons.append(f"receipt asserts public_release=true during private hold until {hold_until}")
    else:
        # Scoped public Atlas publish mode: ALWAYS hard-block held private assets, home leaks, or unattested pushes!
        scan_texts = [name, cmd_str, cwd]
        if isinstance(receipt_obj, dict):
            scan_texts.append(json.dumps(receipt_obj, sort_keys=True))
        outgoing = _git_outgoing_files(cwd) if (push_m and cwd) else []
        scan_texts.extend(outgoing)
        held_hits = _scan_held_private_assets(texts=scan_texts)
        if held_hits:
            held_hit = True
            reasons.append(
                f"JAN7_PRIVATE_HOLD_ASSET_BLOCK: held private gym/brine/track asset(s) detected ({', '.join(held_hits[:6])}) — strictly local until {hold_until}"
            )
        # Scan receipt_path (if provided and NOT a path itself — scan file contents only!) for home-path leaks
        if receipt_path and os.path.isfile(receipt_path):
            hl = check_home_path_leak(file_paths=(receipt_path,), raise_on_fail=False)
            if not hl["ok"]:
                reasons.append(f"HOME_PATH_LEAK_BLOCK: {', '.join(hl['hits'][:4])}")
        # Require passing sb attest OR Host-triggered post-ingest publish for external push/publish commands
        if push_m and not host_triggered:
            aid = (attest_id or "").strip()
            if not aid:
                reasons.append("PUBLIC_PUBLISH_REQUIRES_ATTEST: clean public push/upload requires passing `--attest att-...` (or Host post-ingest trigger)")
            else:
                arow = store.one("SELECT id, ok FROM attests WHERE id=?", (aid,))
                if not arow or not arow["ok"]:
                    reasons.append(f"PUBLIC_PUBLISH_INVALID_ATTEST: attest {aid!r} missing or ok=0")

    if reasons and allow_override and is_privileged and not held_hit:
        return {"enabled": True, "active": True, "hold_until": hold_until, "ok": True, "overridden": True, "reasons": reasons}
    res = {"enabled": True, "active": True, "hold_until": hold_until, "publish_allow_public": allow_pub,
           "ok": not reasons, "held_asset_blocked": held_hit, "reasons": reasons}
    if reasons and raise_on_fail:
        if allow_override and not is_privileged:
            raise PermissionError(f"JAN7_PRIVATE_HOLD_OWNER_ONLY: only owner/switchboard may override private hold ({hold_until})")
        prefix = "JAN7_PRIVATE_HOLD_ASSET_BLOCK" if held_hit else "JAN7_PRIVATE_HOLD_BLOCK"
        raise ValueError(f"{prefix}: project {project!r} (hold until {hold_until}): {'; '.join(reasons)}")
    return res


def check_sutton_regime_gate(store, project, *, name="", argv=(), division=None, regime="", cfg=None):
    """Automatic Sutton-bound regime gating: blocks same-regime launches on saturated divisions until regime shifts."""
    if not project:
        return {"enabled": False, "blocked": False, "matches": []}
    cfg = cfg or get_loop_config(store, project)
    if not cfg.get("sutton_regime_gate"):
        return {"enabled": False, "blocked": False, "matches": []}
    if division:
        divs = store.q("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, _norm_slug(division, "division")))
    else:
        divs = store.q("SELECT * FROM league_divisions WHERE project=?", (project,))
    hay = f"{name or ''} {' '.join(str(a) for a in (argv or ()))}".lower()
    matches = []
    for d in divs:
        pm = (_json_loads(d.get("metadata_json"), {}) or {}).get("poker") or {}
        locked = (pm.get("sutton_locked_regime") or "").strip()
        if not locked:
            continue
        if not division:
            slug_l = d["slug"].lower()
            if slug_l not in hay and slug_l.replace("_", "-") not in hay:
                continue
        eff_reg = (regime or d.get("current_regime") or "__default__").strip()
        if eff_reg == locked:
            matches.append({
                "division": d["slug"],
                "locked_regime": locked,
                "plateau_streak": int(pm.get("plateau_streak") or 0),
                "locked_at": pm.get("sutton_locked_at") or "",
            })
    return {"enabled": True, "blocked": bool(matches), "matches": matches}


def check_launch_gates(store, project, *, name="", argv=(), cwd="", division=None, regime="",
                       attest_id="", receipt_path="", axiom_cert_id="", env=None,
                       allow_nogood=False, allow_private_hold=False,
                       is_privileged=False, host_triggered=False):
    """Unified fail-closed Host launch gate for BOTH `sb chain add` and `sb run` (`jobs.submit`)."""
    ensure_schema(store)
    cfg = get_loop_config(store, project) if project else {"configured": False}
    argv_list = list(argv or ())
    # 0. Mandatory stack-wide Coprocessor Axiom 0 + Axiomatics + Axiom root gate (ZERO EXCEPTIONS, non-overridable)
    from . import coprocessor_axiom as _cax
    axiom_res = _cax.enforce_launch_gate(
        store, project or "", name=name, argv=argv_list, division=division or "",
        axiom_cert_id=axiom_cert_id, receipt_path=receipt_path, attest_id=attest_id,
        env=env, raise_on_fail=True,
    )
    # 1. Jan-7 private-hold guard (blocks held private assets always; allows attested clean public Atlas publishes when publish_allow_public=1)
    hold_res = check_private_hold(
        store, project, name=name, argv=argv_list, cwd=cwd, attest_id=attest_id, receipt_path=receipt_path,
        allow_override=allow_private_hold, is_privileged=is_privileged, host_triggered=host_triggered,
        cfg=cfg, raise_on_fail=True,
    )
    # 2. Zero-Hutter-leak guard
    hutter_res = check_zero_hutter_leak(
        store, project, texts=(name, " ".join(str(a) for a in argv_list), division or "", regime or ""),
        receipt_path=receipt_path, cfg=cfg, raise_on_fail=True,
    )
    # 3. Brine-hard & regime-scoped nogoods
    ng_check = check_launch_nogoods(
        store, project, name=name, argv=argv_list, division=division, regime=regime,
    )
    if ng_check["blocked"]:
        has_brine = any(n.get("brine_hard") for n in ng_check["blocked"])
        if allow_nogood and has_brine and not is_privileged:
            raise PermissionError("LEAGUE_BRINE_OVERRIDE_OWNER_ONLY: only owner/switchboard may bypass brine_hard nogoods")
        if not allow_nogood:
            detail = "; ".join(
                f"[{n['id']} {'BRINE_HARD' if n['brine_hard'] else ('regime=' + (n['regime_scope'] or 'same'))}] {n['rule']}"
                for n in ng_check["blocked"]
            )
            raise ValueError(
                f"LEAGUE_NOGOOD_BLOCK: planned task {name!r} hits active league nogood(s): {detail}. "
                f"Shift division regime (`sb league regime <div > <new_regime>`) or pass `--regime <new_regime>` "
                f"for a bounded regime-shifted scout re-probe (brine_hard overrides are owner-only via --allow-nogood)."
            )
    # 4. Automatic Sutton-bound regime gating
    sutton_res = check_sutton_regime_gate(
        store, project, name=name, argv=argv_list, division=division, regime=regime, cfg=cfg,
    )
    if sutton_res["blocked"] and not (allow_nogood and is_privileged):
        detail = "; ".join(
            f"{m['division']} saturated at regime={m['locked_regime']} (streak={m['plateau_streak']})"
            for m in sutton_res["matches"]
        )
        raise ValueError(
            f"SUTTON_REGIME_GATE_BLOCK: {detail}. Shift regime (`sb league regime <div > <new_regime>`) "
            f"or pass `--regime <new_regime>` before launching another attempt."
        )
    return {"axiom0": axiom_res, "hold": hold_res, "zero_hutter": hutter_res, "ng_check": ng_check, "sutton": sutton_res}


def _read_receipt_json(receipt_path):
    """Read and parse a local JSON receipt file; returns (dict_or_None, error_str)."""
    rp = (receipt_path or "").strip()
    if not rp:
        return None, "missing receipt_path"
    if not os.path.isfile(rp):
        return None, f"receipt_path not found on disk: {rp}"
    try:
        with open(rp, "r", encoding="utf-8") as f:
            raw = f.read(1024 * 1024)
    except OSError as e:
        return None, f"cannot read receipt_path {rp}: {e}"
    try:
        obj = json.loads(raw)
    except ValueError:
        return None, ""  # non-JSON receipt (e.g. text/log) — caller decides if JSON is required
    if not isinstance(obj, dict):
        return None, "JSON receipt root must be an object"
    return obj, ""


def _extract_numeric(obj, keys):
    if not isinstance(obj, dict):
        return None, None
    sources = [obj]
    if isinstance(obj.get("metrics"), dict):
        sources.append(obj["metrics"])
    if isinstance(obj.get("stats"), dict):
        sources.append(obj["stats"])
    for src in sources:
        for k in keys:
            if k in src and src[k] is not None and not isinstance(src[k], bool):
                try:
                    return k, float(src[k])
                except (TypeError, ValueError):
                    return k, float("nan")
    return None, None


def _evaluate_monotonic_gates(
    store, project, div_row, *,
    primary_value=None, job_id="", attest_id="", receipt_path="", receipt_sha256="",
    exclude_entry_id=None, cfg=None,
):
    """Fail-closed Host verification for monotonic champion promotion (exit 0 + attest + receipt parity/err + non-regression)."""
    cfg = cfg or get_loop_config(store, project)
    div_meta = _json_loads((div_row or {}).get("metadata_json"), {}) if div_row else {}
    direction = (div_row or {}).get("direction") or "min"
    primary_metric = (div_row or {}).get("primary_metric") or ""
    require_attest = bool(cfg.get("require_attest_promote") or div_meta.get("require_attest"))
    max_err = div_meta.get("max_err")
    if max_err is None:
        max_err = cfg.get("max_err_ceiling")
    max_err = float(max_err) if max_err is not None else None
    min_speedup = div_meta.get("min_speedup")
    min_speedup = float(min_speedup) if min_speedup is not None else None

    reasons = []
    hard_failure = False
    receipt_obj = None

    # 1. Hub-verified job exit 0
    jid = (job_id or "").strip()
    if not jid:
        reasons.append("MISSING_HUB_JOB: strict monotonic promotion requires a Switchboard job_id")
        hard_failure = True
    else:
        jrow = store.one("SELECT id, state, exit_code, project FROM jobs WHERE id=?", (jid,))
        if not jrow:
            reasons.append(f"UNKNOWN_JOB: {jid!r} not found in Switchboard")
            hard_failure = True
        elif jrow["state"] not in ("finished", "done"):
            reasons.append(f"JOB_NOT_FINISHED: {jid} state={jrow['state']} (must be finished)")
            hard_failure = True
        elif jrow.get("exit_code") != 0:
            reasons.append(f"JOB_NONZERO_EXIT: {jid} exit_code={jrow.get('exit_code')} (must be 0)")
            hard_failure = True

    # 2. Hub-verified passing sb attest
    aid = (attest_id or "").strip()
    if require_attest:
        if not aid:
            reasons.append("MISSING_ATTEST: strict promotion requires passing sb attest receipt (att-...)")
            hard_failure = True
        else:
            arow = store.one("SELECT id, ok FROM attests WHERE id=?", (aid,))
            if not arow or not arow["ok"]:
                reasons.append(f"INVALID_ATTEST: attest {aid!r} missing or ok=0")
                hard_failure = True

    # 3. Host-read receipt file, SHA-256, parity/err/hard gates, zero-Hutter & Jan-7 private-hold
    rp = (receipt_path or "").strip()
    if not rp:
        reasons.append("MISSING_RECEIPT_PATH: strict promotion requires a local host-verifiable receipt file")
        hard_failure = True
    else:
        receipt_obj, rerr = _read_receipt_json(rp)
        if rerr:
            reasons.append(f"RECEIPT_READ_FAIL: {rerr}")
            hard_failure = True
        elif os.path.isfile(rp) and receipt_sha256:
            actual_sha = _sha256_file(rp)
            emb_sha = str((receipt_obj or {}).get("receipt_sha256") or "").lower() if isinstance(receipt_obj, dict) else ""
            if not actual_sha.startswith(receipt_sha256.lower()) and not (emb_sha and emb_sha.startswith(receipt_sha256.lower())):
                reasons.append(f"RECEIPT_SHA_MISMATCH: actual={actual_sha[:16]} expected={receipt_sha256[:16]}")
                hard_failure = True
        zh = check_zero_hutter_leak(store, project, receipt_path=rp, cfg=cfg, raise_on_fail=False)
        if not zh["ok"]:
            reasons.append(f"ZERO_HUTTER_LEAK: forbidden tokens {', '.join(zh['hits'])}")
            hard_failure = True
        ph = check_private_hold(store, project, receipt_path=rp, receipt_obj=receipt_obj, cfg=cfg, raise_on_fail=False)
        if not ph["ok"]:
            reasons.append("JAN7_PRIVATE_HOLD: " + "; ".join(ph["reasons"]))
            hard_failure = True
        if isinstance(receipt_obj, dict):
            m_dict = receipt_obj.get("metrics") if isinstance(receipt_obj.get("metrics"), dict) else {}
            if receipt_obj.get("passed_hard_gates") is False:
                reasons.append("HARD_GATES_FAILED: receipt passed_hard_gates=false")
                hard_failure = True
            if receipt_obj.get("finite_ok") is False or m_dict.get("finite_ok") is False:
                reasons.append("NON_FINITE: receipt finite_ok=false")
                hard_failure = True
            if receipt_obj.get("monotonic_accepted") is False:
                reasons.append("RECEIPT_NON_MONOTONIC: receipt monotonic_accepted=false")
            if receipt_obj.get("parity_ok") is False or receipt_obj.get("certifies_parity") is False:
                reasons.append("PARITY_FAILED: receipt parity_ok=false")
                hard_failure = True
            if receipt_obj.get("ok") is False:
                reasons.append("RECEIPT_NOT_OK: receipt ok=false")
                hard_failure = True
            verdict = str(receipt_obj.get("verdict") or "").strip().upper()
            if verdict in _FAIL_VERDICTS:
                reasons.append(f"RECEIPT_VERDICT_REJECT: verdict={verdict}")
                hard_failure = True
            for fk in ("failure_reasons", "failed_gates"):
                f_reasons = receipt_obj.get(fk)
                if isinstance(f_reasons, list) and f_reasons:
                    reasons.append(f"RECEIPT_{fk.upper()}: " + ",".join(str(x) for x in f_reasons[:6]))
                    hard_failure = True
            for cnt_k, label in (("non_finite_count", "NON_FINITE"), ("zero_scale_count", "ZERO_SCALE"),
                                 ("zero_scale_groups", "ZERO_SCALE")):
                raw_cnt = receipt_obj.get(cnt_k, m_dict.get(cnt_k))
                if raw_cnt is not None:
                    try:
                        if int(raw_cnt) > 0:
                            reasons.append(f"{label}: {cnt_k}={raw_cnt}")
                            hard_failure = True
                    except (TypeError, ValueError):
                        reasons.append(f"{label}: invalid {cnt_k}={raw_cnt!r}")
                        hard_failure = True
            tdiff = receipt_obj.get("toggle_off_diff", m_dict.get("toggle_off_diff"))
            if tdiff is not None:
                try:
                    if not math.isfinite(float(tdiff)) or abs(float(tdiff)) > 1e-6:
                        reasons.append(f"TOGGLE_OFF_PARITY_BREACH: toggle_off_diff={tdiff}")
                        hard_failure = True
                except (TypeError, ValueError):
                    reasons.append(f"TOGGLE_OFF_PARITY_BREACH: invalid toggle_off_diff={tdiff!r}")
                    hard_failure = True
            if max_err is not None:
                ek, ev = _extract_numeric(receipt_obj, _ERR_KEYS)
                if ev is not None:
                    if not math.isfinite(ev) or ev > max_err:
                        reasons.append(f"ERR_CEILING_EXCEEDED: {ek}={ev} > {max_err:g}")
                        hard_failure = True
            if min_speedup is not None:
                sk, sv = _extract_numeric(receipt_obj, _SPEEDUP_KEYS)
                if sv is not None and (not math.isfinite(sv) or sv < min_speedup):
                    reasons.append(f"SPEEDUP_BELOW_FLOOR: {sk}={sv} < {min_speedup:g}")

    # 4. Extract / validate primary_value from receipt & enforce monotonic non-regression vs Trusted Champion
    eff_val = primary_value
    if isinstance(receipt_obj, dict):
        cand_keys = ([primary_metric] if primary_metric else []) + [
            "primary_value", "objective", "final_mse_norm", "mse_norm", "mse",
            "geo_speedup_x", "speedup_x", "verified_clean_ops", "clean_rungs_total",
            "max_abs_err", "parity_pass_rate", "eval_rank_score",
        ]
        rk, rv = _extract_numeric(receipt_obj, cand_keys)
        if rv is not None:
            if not math.isfinite(rv):
                reasons.append(f"NON_FINITE_METRIC: receipt {rk}={rv}")
                hard_failure = True
            elif eff_val is None:
                eff_val = rv
            elif primary_metric and rk == primary_metric and abs(float(eff_val) - rv) > max(1e-6, abs(rv) * 1e-4):
                reasons.append(f"RECEIPT_VALUE_MISMATCH: claimed {eff_val} != receipt {rk}={rv}")
                hard_failure = True

    if eff_val is None or not math.isfinite(float(eff_val)):
        reasons.append("MISSING_OR_NONFINITE_PRIMARY_VALUE: cannot certify monotonic promotion without finite primary_value")
        hard_failure = True
    elif div_row:
        champ_id = div_row.get("trusted_champion_id") or ""
        if champ_id and champ_id != exclude_entry_id:
            crow = store.one("SELECT id, name, primary_value FROM league_entries WHERE id=?", (champ_id,))
            if crow and crow.get("primary_value") is not None:
                cval = float(crow["primary_value"])
                regressed = (float(eff_val) > cval) if direction == "min" else (float(eff_val) < cval)
                if regressed:
                    reasons.append(
                        f"MONOTONIC_REGRESSION: {eff_val:g} regresses vs Trusted Champion {crow['name']}={cval:g} (direction={direction})"
                    )

    return {
        "ok": len(reasons) == 0,
        "hard_failure": hard_failure,
        "reasons": reasons,
        "primary_value": eff_val,
        "receipt": receipt_obj,
    }


def _has_receipt(entry):
    return bool(
        (entry.get("receipt_path") or "").strip()
        or (entry.get("receipt_sha256") or "").strip()
        or (entry.get("job_id") or "").strip()
        or (entry.get("attest_id") or "").strip()
    )


def _is_better(val, ref, direction):
    if val is None or ref is None:
        return False
    return (val < ref) if direction == "min" else (val > ref)


def _log_event(store, project, division, entry_id, action, from_state="", to_state="", actor="owner", detail=None):
    store.x(
        "INSERT INTO league_events(project,division,entry_id,action,from_state,to_state,actor,detail_json,at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (project, division or "", entry_id or "", action, from_state or "", to_state or "",
         actor or "owner", json.dumps(detail or {}, sort_keys=True), now()),
    )


def _reference_value(store, project, div_slug, *, exclude_entry_id=None):
    """Return current reference metric value (Trusted Champion, baseline, or best [T]) for directional gain."""
    div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
    if not div:
        return None
    for ref_id in (div.get("trusted_champion_id"), div.get("baseline_entry_id")):
        if ref_id and ref_id != exclude_entry_id:
            r = store.one("SELECT primary_value FROM league_entries WHERE id=?", (ref_id,))
            if r and r["primary_value"] is not None:
                return float(r["primary_value"])
    rows = store.q(
        "SELECT id, belnap, primary_value FROM league_entries WHERE project=? AND division=?",
        (project, div_slug),
    )
    t_vals = [
        float(r["primary_value"])
        for r in rows
        if r["belnap"] == "T" and r["primary_value"] is not None and r["id"] != exclude_entry_id
    ]
    if not t_vals:
        return None
    return min(t_vals) if div["direction"] == "min" else max(t_vals)


def _norm_offsets(raw):
    if raw is None or raw == "":
        return list(DEFAULT_TELESCOPE_OFFSETS)
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise ValueError(f"telescope_offsets must be comma-string or int list (got {raw!r})")
    out = []
    for p in parts:
        try:
            n = int(p)
        except (TypeError, ValueError):
            raise ValueError(f"telescope offset must be a positive int (got {p!r})")
        if n <= 0:
            raise ValueError(f"telescope offset must be > 0 (got {n})")
        out.append(n)
    if not out or len(out) > 16:
        raise ValueError("telescope_offsets must have 1..16 positive ints")
    return out


def _bird_view(row):
    if not row:
        return None
    return {
        "id": row["id"],
        "bird_id": row["id"],
        "project": row["project"],
        "division": row["division"],
        "entry_id": row["entry_id"],
        "target_milestone": row.get("target_milestone") or "",
        "regime": row.get("regime") or "",
        "gain": row.get("gain"),
        "noise_floor": float(row.get("noise_floor") or 0.0),
        "min_gain": float(row.get("min_gain") or 0.0),
        "min_snr": float(row.get("min_snr") or 2.0),
        "snr": row.get("snr"),
        "gate_reason": row.get("gate_reason") or "",
        "status": row.get("status") or "dispatched",
        "plank_scale": float(row.get("plank_scale") if row.get("plank_scale") is not None else DEFAULT_PLANK_SCALE),
        "telescope_offsets": _json_loads(row.get("offsets_json"), list(DEFAULT_TELESCOPE_OFFSETS)),
        "fleas": _json_loads(row.get("fleas_json"), []),
        "ants": _json_loads(row.get("ants_json"), []),
        "seam_planks": _json_loads(row.get("seam_planks_json"), []),
        "inverse_brine": _json_loads(row.get("inverse_brine_json"), []),
        "brine_nogoods": _json_loads(row.get("brine_nogoods_json"), []),
        "claimed_branches": _json_loads(row.get("claimed_branches_json"), []),
        "actor": row.get("actor") or "owner",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _default_target_milestone(store, project, fallback_div):
    ms = store.q(
        "SELECT * FROM league_divisions WHERE project=? AND kind='milestone' ORDER BY slug ASC",
        (project,),
    )
    for d in ms:
        has_t = store.one(
            "SELECT 1 n FROM league_entries WHERE project=? AND division=? AND belnap='T' LIMIT 1",
            (project, d["slug"]),
        )
        if not has_t:
            return d["slug"]
    return ms[0]["slug"] if ms else fallback_div


def _maybe_dispatch_bird(store, project, entry_row, div_row, b, *, prev_ref_val=None, actor="owner"):
    """Evaluate opt-in `--dispatch-bird` (M83 + M85) when requested on add/observe/promote.

    Zero side effects when `dispatch_bird` is falsy. When requested:
    - Gates on `belnap == 'T'`, positive directional marginal gain >= min_gain, SNR >= min_snr (when
      noise_floor > 0), and optional eta_hyp / flip_rate orbit guards.
    - On PASS: persists a `league_bird_dispatches` record seeded with opposite-polarity Fleas (`nogood_W+` /
      `greedy_W-`) at dilated `telescope_offsets` (default `[1, 3, 5, 12]`) and logs a `bird_dispatch` event.
    - On GATE REJECT: logs `bird_dispatch_gated` and returns `{dispatched: False, reason, ...}` without failing.
    """
    if not b or not b.get("dispatch_bird"):
        return None
    ensure_schema(store)
    offsets = _norm_offsets(b.get("telescope_offsets") if "telescope_offsets" in b else b.get("offsets"))
    plank_scale = _norm_float(b.get("plank_scale"), "plank_scale")
    plank_scale = float(plank_scale) if plank_scale is not None else DEFAULT_PLANK_SCALE
    if plank_scale <= 0.0 or plank_scale >= MAX_FLEA_PLANK_SCALE:
        raise ValueError(
            f"OVERWEIGHT_FLEA: plank_scale must be strictly in (0, {MAX_FLEA_PLANK_SCALE}) "
            f"(<< 0.1x Bird step; Fleas are non-walking 1-shot micro-probes; got {plank_scale})"
        )
    noise_floor = _norm_float(b.get("noise_floor"), "noise_floor")
    noise_floor = float(noise_floor) if noise_floor is not None else 0.0
    if noise_floor < 0:
        raise ValueError("noise_floor must be >= 0")
    min_gain = _norm_float(b.get("min_gain"), "min_gain")
    min_gain = float(min_gain) if min_gain is not None else 0.0
    min_snr = _norm_float(b.get("min_snr"), "min_snr")
    min_snr = float(min_snr) if min_snr is not None else 2.0
    eta_hyp = _norm_float(b.get("eta_hyp"), "eta_hyp")
    min_eta_hyp = _norm_float(b.get("min_eta_hyp"), "min_eta_hyp")
    min_eta_hyp = float(min_eta_hyp) if min_eta_hyp is not None else 0.55
    flip_rate = _norm_float(b.get("flip_rate"), "flip_rate")
    max_flip_rate = _norm_float(b.get("max_flip_rate"), "max_flip_rate")
    max_flip_rate = float(max_flip_rate) if max_flip_rate is not None else 0.05

    explicit_gain = _norm_float(b.get("gain"), "gain")
    gain = explicit_gain
    if gain is None and entry_row.get("primary_value") is not None and prev_ref_val is not None:
        direction = (div_row or {}).get("direction") or "min"
        pval = float(entry_row["primary_value"])
        gain = round((prev_ref_val - pval) if direction == "min" else (pval - prev_ref_val), 9)

    snr = round(gain / noise_floor, 4) if (gain is not None and noise_floor > 0) else None
    gate_reason = "marginal_t_dispatch_bird"
    dispatched = True
    if entry_row["belnap"] != "T":
        dispatched, gate_reason = False, "state_not_T"
    elif gain is None or gain <= 0:
        dispatched, gate_reason = False, "no_marginal_gain"
    elif gain < min_gain:
        dispatched, gate_reason = False, "below_min_gain_brine"
    elif noise_floor > 0 and (snr is None or snr < min_snr):
        dispatched, gate_reason = False, "within_noise_floor_brine"
    elif eta_hyp is not None and eta_hyp < min_eta_hyp:
        dispatched, gate_reason = False, "orbit_chatter_reject"
    elif flip_rate is not None and flip_rate > max_flip_rate:
        dispatched, gate_reason = False, "flip_rate_exceeded"

    target_ms = (b.get("target_milestone") or "").strip()[:120] or _default_target_milestone(
        store, project, entry_row["division"]
    )
    regime = entry_row.get("regime") or ((div_row or {}).get("current_regime") or "")

    if not dispatched:
        _log_event(
            store, project, entry_row["division"], entry_row["id"], "bird_dispatch_gated",
            from_state=entry_row["belnap"], to_state=entry_row["belnap"], actor=actor,
            detail={"reason": gate_reason, "gain": gain, "noise_floor": noise_floor, "snr": snr,
                    "target_milestone": target_ms, "regime": regime},
        )
        return {
            "dispatched": False,
            "bird_id": None,
            "reason": gate_reason,
            "division": entry_row["division"],
            "entry_id": entry_row["id"],
            "target_milestone": target_ms,
            "regime": regime,
            "gain": gain,
            "noise_floor": noise_floor,
            "snr": snr,
            "telescope_offsets": offsets,
        }

    ts = now()
    tok = secrets.token_hex(4)
    bid = f"bird-{tok}"
    fleas = []
    for idx, off in enumerate(offsets):
        pol = FLEA_POLARITIES[idx % len(FLEA_POLARITIES)]
        fleas.append({
            "flea_id": f"flea-{tok}-{idx + 1}",
            "offset": off,
            "polarity": pol,
            "branch": f"{entry_row['name']}@+{off}:{pol}",
            "plank_cost": plank_scale,
            "walks": False,  # hard M85 invariant: plank-scale fleas never walk
            "outcome": "pending",
            "measured_gain": None,
            "spawned_ant_id": None,
            "cast_plank_id": None,
            "nogood_id": None,
            "receipt_path": "",
            "note": "",
            "updated_at": ts,
        })
    store.x(
        "INSERT INTO league_bird_dispatches(id,project,division,entry_id,target_milestone,regime,gain,noise_floor,"
        "min_gain,min_snr,snr,gate_reason,status,offsets_json,plank_scale,fleas_json,ants_json,seam_planks_json,"
        "inverse_brine_json,brine_nogoods_json,claimed_branches_json,actor,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (bid, project, entry_row["division"], entry_row["id"], target_ms, regime, gain, noise_floor,
         min_gain, min_snr, snr, gate_reason, "dispatched", json.dumps(offsets), plank_scale, json.dumps(fleas),
         "[]", "[]", "[]", "[]", "[]", actor, ts, ts),
    )
    _log_event(
        store, project, entry_row["division"], entry_row["id"], "bird_dispatch",
        from_state=entry_row["belnap"], to_state=f"BIRD:{bid}", actor=actor,
        detail={
            "bird_id": bid, "division": entry_row["division"], "entry_id": entry_row["id"],
            "target_milestone": target_ms, "regime": regime, "gain": gain, "noise_floor": noise_floor,
            "snr": snr, "plank_scale": plank_scale, "telescope_offsets": offsets,
            "fleas": [{"flea_id": f["flea_id"], "offset": f["offset"], "polarity": f["polarity"],
                       "plank_cost": plank_scale, "walks": False} for f in fleas],
        },
    )
    bv = _bird_view(store.one("SELECT * FROM league_bird_dispatches WHERE id=?", (bid,)))
    return {**bv, "dispatched": True, "reason": gate_reason}


def list_birds(store, project, *, division=None, limit=30):
    """Return Bird dispatches (with in-flight Fleas, spawned Ants, and Brine nogoods) for `project`."""
    ensure_schema(store)
    sql = "SELECT * FROM league_bird_dispatches WHERE project=?"
    params = [project]
    if division:
        sql += " AND division=?"
        params.append(division)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 200)))
    return {"project": project, "birds": [_bird_view(r) for r in store.q(sql, params)]}


def record_flea_outcome(store, project, bird_id, b, *, actor="owner"):
    """Resolve an in-flight plank-scale (non-walking) Flea probe on `bird_id` (M83 + M85):
      - outcome `brine` / `brine_assumption` (immediate non-good POP): records a contestable regime-scoped
        BrineAssumption (`brine_hard=0`) in `league_nogoods` and marks branch claimed (Bird flies over, 0 double-pay).
      - outcome `plank` / `inverse_brine` / `seam_plank` (surviving !POP -> step+1 plank boundary check): parks
        branch in `inverse_brine` and, when `cliff_branch` is given, casts a `SeamPlank` (`plank-<8hex>`) marking
        the exact ridge/hole cliff (plus optional contestable BrineAssumption on `cliff_branch`).
      - outcome `good` / `good_spawn_ant` (confirmed Good): spawns a local AntWalk toward `bird.target_milestone`
        with zero double-pay over already Ant-claimed or Brine branches (never touches `[T:CHAMP]`).
    """
    ensure_schema(store)
    if b.get("walks"):
        raise ValueError("OVERWEIGHT_FLEA: plank-scale Fleas never walk (walks must be False)")
    raw_out = str(b.get("outcome") or "").strip().lower()
    if raw_out in ("good", "good_spawn_ant", "ant"):
        outcome = "good_spawn_ant"
    elif raw_out in ("plank", "inverse_brine", "seam_plank"):
        outcome = "inverse_brine"
    elif raw_out in ("brine", "brine_assumption", "non_good", "nogood"):
        outcome = "brine_assumption"
    else:
        raise ValueError("outcome must be 'good' (good_spawn_ant), 'plank' (inverse_brine/SeamPlank), or 'brine' (brine_assumption)")
    sel = str(b.get("flea_id") or b.get("flea") or b.get("offset") or "").strip()
    if not sel:
        raise ValueError("flea_id or offset is required")
    mgain = _norm_float(b.get("gain") if "gain" in b else b.get("measured_gain"), "gain")
    branch_override = (b.get("branch") or "").strip()[:140]
    cliff_branch = (b.get("cliff_branch") or "").strip()[:140]
    pattern = (b.get("match_pattern") or b.get("pattern") or "").strip()[:200]
    rule_override = (b.get("rule") or b.get("nogood") or "").strip()[:400]
    note = (b.get("note") or "").strip()[:400]
    spawn_entry = bool(b.get("spawn_entry", True))
    rp, rsha, jid, aid, sec = _verify_receipt_links(
        store,
        receipt_path=b.get("receipt_path") or b.get("receipt") or "",
        receipt_sha256=b.get("receipt_sha256") or b.get("sha256") or "",
        job_id=b.get("job_id") or b.get("job") or "",
        attest_id=b.get("attest_id") or b.get("attest") or "",
        secondary=b.get("secondary") if isinstance(b.get("secondary"), dict) else {},
    )
    ts = now()

    with _LOCK:
        brow = store.one("SELECT * FROM league_bird_dispatches WHERE id=?", (bird_id,))
        if not brow:
            raise LookupError(f"unknown bird dispatch {bird_id!r}")
        if project and brow["project"] != project:
            raise PermissionError(f"bird dispatch {bird_id!r} belongs to project {brow['project']!r}, not {project!r}")
        fleas = _json_loads(brow.get("fleas_json"), [])
        ants = _json_loads(brow.get("ants_json"), [])
        seam_planks = _json_loads(brow.get("seam_planks_json"), [])
        inv_brine = _json_loads(brow.get("inverse_brine_json"), [])
        brine_ids = _json_loads(brow.get("brine_nogoods_json"), [])
        claimed = _json_loads(brow.get("claimed_branches_json"), [])

        idx = None
        for i, f in enumerate(fleas):
            if f.get("flea_id") == sel or str(f.get("offset")) == sel:
                idx = i
                break
        if idx is None:
            raise LookupError(f"flea {sel!r} not found on {bird_id}")

        flea = dict(fleas[idx])
        if branch_override:
            flea["branch"] = branch_override
        flea["walks"] = False
        flea.setdefault("plank_cost", float(brow.get("plank_scale") or DEFAULT_PLANK_SCALE))
        flea["outcome"] = outcome
        if mgain is not None:
            flea["measured_gain"] = mgain
        if rp:
            flea["receipt_path"] = rp
        if note:
            flea["note"] = note
        flea["updated_at"] = ts

        spawned_ant = None
        spawned_league_entry = None
        cast_plank = None
        nogood = None
        already_claimed = False
        regime = (b.get("regime") or brow.get("regime") or "").strip()[:120]

        def _cast_seam_plank(good_b, cliff_b):
            pid_plank = f"plank-{secrets.token_hex(4)}"
            pl = {
                "plank_id": pid_plank,
                "good_branch": good_b,
                "cliff_branch": cliff_b,
                "source_flea_id": flea["flea_id"],
                "offset": flea["offset"],
                "polarity": flea["polarity"],
                "regime": regime,
                "note": note,
                "cast_at": ts,
            }
            seam_planks.append(pl)
            flea["cast_plank_id"] = pid_plank
            if cliff_b and cliff_b not in claimed:
                claimed.append(cliff_b)
            _log_event(
                store, brow["project"], brow["division"], brow["entry_id"], "flea_cast_seam_plank",
                from_state=flea["flea_id"], to_state=f"PLANK:{pid_plank}", actor=actor,
                detail={"bird_id": bird_id, "plank_id": pid_plank, "good_branch": good_b,
                        "cliff_branch": cliff_b, "regime": regime},
            )
            return pl

        if outcome == "good_spawn_ant":
            if flea["branch"] in claimed:
                already_claimed = True
            else:
                claimed.append(flea["branch"])
                ant_id = f"ant-{secrets.token_hex(4)}"
                flea["spawned_ant_id"] = ant_id
                ant_entry_id = ""
                if spawn_entry:
                    e_name = (b.get("entry_name") or f"ant_{flea['branch']}")[:140]
                    e_val = _norm_float(b.get("value"), "value")
                    spawned_league_entry = upsert_entry(store, brow["project"], {
                        "division": brow["division"],
                        "name": e_name,
                        "state": "U",
                        "value": e_val,
                        "secondary": {**sec, "spawned_by_bird": bird_id, "spawned_by_flea": flea["flea_id"], "ant_id": ant_id},
                        "receipt_path": rp,
                        "receipt_sha256": rsha,
                        "job_id": jid,
                        "attest_id": aid,
                        "regime": regime,
                        "note": note or f"Ant walk spawned by plank-flea {flea['flea_id']} ({flea['polarity']} +{flea['offset']}) -> {brow['target_milestone']}",
                    }, actor=actor)
                    ant_entry_id = spawned_league_entry["id"]
                spawned_ant = {
                    "ant_id": ant_id,
                    "spawned_by_flea_id": flea["flea_id"],
                    "offset": flea["offset"],
                    "polarity": flea["polarity"],
                    "branch": flea["branch"],
                    "target_milestone": brow.get("target_milestone") or "",
                    "regime": regime,
                    "status": "walking",
                    "entry_id": ant_entry_id,
                    "measured_gain": mgain,
                    "note": note,
                    "spawned_at": ts,
                }
                ants.append(spawned_ant)
                _log_event(
                    store, brow["project"], brow["division"], ant_entry_id or brow["entry_id"], "flea_good_spawn_ant",
                    from_state=flea["flea_id"], to_state=f"ANT:{ant_id}", actor=actor,
                    detail={"bird_id": bird_id, "flea_id": flea["flea_id"], "ant_id": ant_id,
                            "branch": flea["branch"], "target_milestone": brow.get("target_milestone") or "", "gain": mgain},
                )
            if cliff_branch:
                cast_plank = _cast_seam_plank(flea["branch"], cliff_branch)
        elif outcome == "inverse_brine":
            if flea["branch"] not in inv_brine:
                inv_brine.append(flea["branch"])
            if cliff_branch:
                cast_plank = _cast_seam_plank(flea["branch"], cliff_branch)
                rule_txt = rule_override or (
                    f"SeamPlank cliff ({cast_plank['plank_id']}, {flea['polarity']} +{flea['offset']} on {bird_id}): "
                    f"{cliff_branch} adjacent cliff from {flea['branch']}" + (f" — {note}" if note else "")
                )
                nogood = add_nogood(store, brow["project"], {
                    "division": brow["division"],
                    "entry_id": brow["entry_id"],
                    "rule": rule_txt,
                    "match_pattern": pattern,
                    "regime_scope": regime,
                    "brine_hard": False,
                    "evidence": aid or jid or rp or f"{bird_id}/{cast_plank['plank_id']}",
                }, actor=actor)
                flea["nogood_id"] = nogood["id"]
                if nogood["id"] not in brine_ids:
                    brine_ids.append(nogood["id"])
            else:
                _log_event(
                    store, brow["project"], brow["division"], brow["entry_id"], "flea_inverse_brine",
                    from_state=flea["flea_id"], to_state="INVERSE_BRINE", actor=actor,
                    detail={"bird_id": bird_id, "flea_id": flea["flea_id"], "branch": flea["branch"],
                            "regime": regime, "gain": mgain},
                )
        else:
            if flea["branch"] not in claimed:
                claimed.append(flea["branch"])
            rule_txt = rule_override or (
                f"Brine assumption ({flea['polarity']} +{flea['offset']} on {bird_id}): "
                f"{flea['branch']} non-good" + (f" (gain={mgain})" if mgain is not None else "")
                + (f" — {note}" if note else "")
            )
            nogood = add_nogood(store, brow["project"], {
                "division": brow["division"],
                "entry_id": brow["entry_id"],
                "rule": rule_txt,
                "match_pattern": pattern,
                "regime_scope": regime,
                "brine_hard": False,  # contestable Brine assumption; auto-peeled on regime shift
                "evidence": aid or jid or rp or f"{bird_id}/{flea['flea_id']}",
            }, actor=actor)
            flea["nogood_id"] = nogood["id"]
            if nogood["id"] not in brine_ids:
                brine_ids.append(nogood["id"])
            _log_event(
                store, brow["project"], brow["division"], brow["entry_id"], "flea_brine_assumption",
                from_state=flea["flea_id"], to_state=f"BRINE:{nogood['id']}", actor=actor,
                detail={"bird_id": bird_id, "flea_id": flea["flea_id"], "nogood_id": nogood["id"],
                        "branch": flea["branch"], "regime": regime, "gain": mgain},
            )

        fleas[idx] = flea
        new_status = "flying" if any(f.get("outcome") == "pending" for f in fleas) else "arrived"
        store.x(
            "UPDATE league_bird_dispatches SET status=?, fleas_json=?, ants_json=?, seam_planks_json=?, "
            "inverse_brine_json=?, brine_nogoods_json=?, claimed_branches_json=?, updated_at=? WHERE id=?",
            (new_status, json.dumps(fleas), json.dumps(ants), json.dumps(seam_planks),
             json.dumps(inv_brine), json.dumps(brine_ids), json.dumps(claimed), ts, bird_id),
        )
        bv = _bird_view(store.one("SELECT * FROM league_bird_dispatches WHERE id=?", (bird_id,)))
        poker_event = None
        if cast_plank is not None:
            poker_event = _maybe_poke_seam_plank(store, brow["project"], brow["division"], bird_id, cast_plank, nogood)
        if outcome in ("brine", "inverse_brine"):
            _step_telescope_locked(store, brow["project"], trigger="flea_brine", force=True)
    return {
        "bird": bv,
        "flea": flea,
        "spawned_ant": spawned_ant,
        "spawned_entry": spawned_league_entry,
        "cast_plank": cast_plank,
        "nogood": nogood,
        "already_claimed": already_claimed,
        "poker_event": poker_event,
    }


def _recompute_deltas(store, project, div_slug):
    """Recompute paired delta_vs_champion for all numeric entries in (project, div_slug)."""
    div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
    if not div:
        return
    ref_val = None
    for ref_id in (div.get("trusted_champion_id"), div.get("baseline_entry_id")):
        if ref_id:
            r = store.one("SELECT primary_value FROM league_entries WHERE id=?", (ref_id,))
            if r and r["primary_value"] is not None:
                ref_val = float(r["primary_value"])
                break
    rows = store.q(
        "SELECT id, belnap, primary_value FROM league_entries WHERE project=? AND division=?",
        (project, div_slug),
    )
    if ref_val is None:
        t_vals = [float(r["primary_value"]) for r in rows if r["belnap"] == "T" and r["primary_value"] is not None]
        if t_vals:
            ref_val = min(t_vals) if div["direction"] == "min" else max(t_vals)
    for r in rows:
        delta = round(float(r["primary_value"]) - ref_val, 6) if (ref_val is not None and r["primary_value"] is not None) else None
        store.x("UPDATE league_entries SET delta_vs_champion=? WHERE id=?", (delta, r["id"]))


def _entry_view(row, div=None):
    if not row:
        return None
    sec = _json_loads(row.get("secondary_json"), {})
    sh = _json_loads(row.get("shadow_json"), {})
    belnap = row["belnap"]
    cur_reg = (div or {}).get("current_regime") or ""
    scout_status = row.get("scout_status") or ""
    scout_regime = row.get("scout_regime") or ""
    if belnap == "F" and scout_status == "SCOUT_ELIGIBLE" and scout_regime:
        display_state = f"SCOUT_ELIGIBLE@{scout_regime}"
    elif belnap == "T" and row.get("is_champion"):
        display_state = "T:CHAMP"
    elif belnap == "B" and row.get("pending_action"):
        display_state = f"B:{row['pending_action']}"
    else:
        display_state = belnap
    return {
        "id": row["id"],
        "project": row["project"],
        "division": row["division"],
        "name": row["name"],
        "belnap": belnap,
        "display_state": display_state,
        "is_champion": bool(row.get("is_champion")),
        "pending_action": row.get("pending_action") or "",
        "obs_count": int(row.get("obs_count") or 0),
        "delay_until_obs": int(row.get("delay_until_obs") or 0),
        "primary_value": row.get("primary_value"),
        "delta_vs_champion": row.get("delta_vs_champion"),
        "secondary": sec,
        "shadow": sh,
        "receipt_path": row.get("receipt_path") or "",
        "receipt_sha256": row.get("receipt_sha256") or "",
        "job_id": row.get("job_id") or "",
        "attest_id": row.get("attest_id") or "",
        "regime": row.get("regime") or "",
        "prior_signal": bool(row.get("prior_signal")),
        "scout_status": scout_status,
        "scout_regime": scout_regime,
        "current_division_regime": cur_reg,
        "note": row.get("note") or "",
        "actor": row.get("actor") or "owner",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _nogood_view(row):
    if not row:
        return None
    return {
        "id": row["id"],
        "project": row["project"],
        "division": row["division"],
        "entry_id": row.get("entry_id") or "",
        "rule": row["rule"],
        "match_pattern": row.get("match_pattern") or "",
        "regime_scope": row.get("regime_scope") or "",
        "brine_hard": bool(row.get("brine_hard")),
        "evidence": row.get("evidence") or "",
        "active": bool(row.get("active")),
        "retired_reason": row.get("retired_reason") or "",
        "actor": row.get("actor") or "owner",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def upsert_division(store, project, b, *, actor="owner"):
    """Create or update a project-scoped league division or milestone slot."""
    ensure_schema(store)
    slug = _norm_slug(b.get("slug") or b.get("division") or b.get("name"), "division")
    title = (b.get("title") or slug).strip()[:160]
    kind = (b.get("kind") or "bracket").strip().lower()
    if kind not in DIVISION_KINDS:
        raise ValueError(f"kind must be one of {DIVISION_KINDS} (got {kind!r})")
    direction = (b.get("direction") or "min").strip().lower()
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS} (got {direction!r})")
    primary_metric = (b.get("primary_metric") or b.get("metric") or "").strip()[:80]
    gate_spec = (b.get("gate_spec") or b.get("gate") or "").strip()[:400]
    target_val = _norm_float(b.get("target_value") if "target_value" in b else b.get("target"), "target")
    delay_obs = int(b["delay_obs"]) if b.get("delay_obs") is not None else 1
    if delay_obs < 0 or delay_obs > 10:
        raise ValueError("delay_obs must be 0..10")
    cur_reg = (b.get("current_regime") or b.get("regime") or "").strip()[:120]
    meta = dict(b.get("metadata") if isinstance(b.get("metadata"), dict) else {})
    if b.get("tags") is not None:
        meta["tags"] = _norm_tags(b.get("tags"))
    ts = now()
    did = f"{project}:{slug}"
    with _LOCK:
        existing = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, slug))
        if existing:
            prev_meta = _json_loads(existing.get("metadata_json"), {})
            prev_meta.update(meta)
            store.x(
                "UPDATE league_divisions SET title=?, kind=?, primary_metric=?, direction=?, gate_spec=?, "
                "target_value=?, delay_obs=?, current_regime=?, metadata_json=?, updated_at=? WHERE id=?",
                (
                    title if b.get("title") else existing["title"],
                    kind if b.get("kind") else existing["kind"],
                    primary_metric if ("primary_metric" in b or "metric" in b) else existing["primary_metric"],
                    direction if b.get("direction") else existing["direction"],
                    gate_spec if ("gate_spec" in b or "gate" in b) else existing["gate_spec"],
                    target_val if ("target_value" in b or "target" in b) else existing["target_value"],
                    delay_obs if b.get("delay_obs") is not None else existing["delay_obs"],
                    cur_reg if ("current_regime" in b or "regime" in b) else existing["current_regime"],
                    json.dumps(prev_meta, sort_keys=True),
                    ts,
                    existing["id"],
                ),
            )
            _recompute_deltas(store, project, slug)
            _log_event(store, project, slug, "", "division_update", actor=actor, detail={"kind": kind, "regime": cur_reg})
        else:
            store.x(
                "INSERT INTO league_divisions(id,project,slug,title,kind,primary_metric,direction,gate_spec,"
                "target_value,delay_obs,current_regime,metadata_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (did, project, slug, title, kind, primary_metric, direction, gate_spec, target_val, delay_obs,
                 cur_reg, json.dumps(meta, sort_keys=True), ts, ts),
            )
            _log_event(store, project, slug, "", "division_create", actor=actor, detail={"kind": kind, "regime": cur_reg})
        row = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, slug))
    return _division_summary(store, row)


def shift_regime(store, project, div_slug, new_regime, *, actor="owner", note=""):
    """Shift a division's active regime_sig / TLPQ and auto-mark prior-signal [F] arms as SCOUT_ELIGIBLE@new_regime.

    Hard brine rules (`brine_hard=1`) and `[T]` Trusted Champion remain untouched.
    """
    ensure_schema(store)
    slug = _norm_slug(div_slug, "division")
    reg = (new_regime or "").strip()[:120]
    if not reg:
        raise ValueError("regime is required")
    ts = now()
    with _LOCK:
        div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, slug))
        if not div:
            raise LookupError(f"unknown division {slug!r} on project {project!r}")
        old_reg = div.get("current_regime") or ""
        meta = _json_loads(div.get("metadata_json"), {})
        if isinstance(meta.get("poker"), dict):
            meta["poker"]["plateau_streak"] = 0
            meta["poker"]["plateau_entries"] = []
            meta["poker"]["last_sutton_streak_escalated"] = 0
            meta["poker"]["sutton_locked_regime"] = ""
            meta["poker"]["sutton_locked_at"] = ""
        store.x("UPDATE league_divisions SET current_regime=?, metadata_json=?, updated_at=? WHERE id=?",
                (reg, json.dumps(meta, sort_keys=True), ts, div["id"]))
        # Find active brine_hard entry ids in this division so hard brine failures never auto-reopen
        hard_entries = {
            r["entry_id"] for r in store.q(
                "SELECT entry_id FROM league_nogoods WHERE project=? AND active=1 AND brine_hard=1 AND entry_id<>''",
                (project,),
            )
        }
        reopened = []
        f_rows = store.q(
            "SELECT * FROM league_entries WHERE project=? AND division=? AND belnap='F'",
            (project, slug),
        )
        for row in f_rows:
            if row["id"] in hard_entries:
                continue
            has_signal = bool(row.get("prior_signal") or row.get("primary_value") is not None
                              or _json_loads(row.get("shadow_json"), {}))
            if not has_signal:
                continue
            if (row.get("regime") or "") != reg:
                store.x(
                    "UPDATE league_entries SET scout_status='SCOUT_ELIGIBLE', scout_regime=?, updated_at=? WHERE id=?",
                    (reg, ts, row["id"]),
                )
                reopened.append(row["id"])
                _log_event(
                    store, project, slug, row["id"], "scout_eligible",
                    from_state=f"F@{row.get('regime') or 'unscoped'}",
                    to_state=f"SCOUT_ELIGIBLE@{reg}",
                    actor=actor,
                    detail={"old_regime": old_reg, "new_regime": reg, "note": note},
                )
        _log_event(
            store, project, slug, "", "regime_shift",
            from_state=old_reg, to_state=reg, actor=actor,
            detail={"scout_eligible_entries": reopened, "note": note},
        )
        rebase_res = _auto_rebase_pockets_locked(
            store, project, f"regime:{slug}:{reg}", division=slug, actor=actor,
        )
        div2 = store.one("SELECT * FROM league_divisions WHERE id=?", (div["id"],))
    out = {
        "division": _division_summary(store, div2),
        "old_regime": old_reg,
        "new_regime": reg,
        "scout_eligible": reopened,
    }
    if rebase_res["flagged"]:
        out["unported_carryover"] = rebase_res["flagged"]
    if rebase_res.get("poker_event"):
        out["poker_event"] = rebase_res["poker_event"]
    return out


def upsert_entry(store, project, b, *, actor="owner"):
    """Create or update an arm/cell entry in a division with host-verified receipt links and paired deltas."""
    ensure_schema(store)
    div_slug = _norm_slug(b.get("division"), "division")
    name = (b.get("name") or "").strip()[:140]
    if not name:
        raise ValueError("entry name is required")
    belnap = (b.get("belnap") or b.get("state") or "U").strip().upper()
    if belnap not in BELNAP_STATES:
        raise ValueError(f"state must be one of {BELNAP_STATES} (got {belnap!r})")
    pval = _norm_float(b.get("primary_value") if "primary_value" in b else b.get("value"), "value")
    sec_in = dict(b.get("secondary") if isinstance(b.get("secondary"), dict) else {})
    if b.get("tags") is not None:
        sec_in["tags"] = _norm_tags(b.get("tags"))
    rp, rsha, jid, aid, sec = _verify_receipt_links(
        store,
        receipt_path=b.get("receipt_path") or b.get("receipt") or "",
        receipt_sha256=b.get("receipt_sha256") or b.get("sha256") or "",
        job_id=b.get("job_id") or b.get("job") or "",
        attest_id=b.get("attest_id") or b.get("attest") or "",
        secondary=sec_in,
    )
    want_champ = bool(b.get("is_champion") or b.get("champion"))
    note = (b.get("note") or "").strip()[:600]
    ts = now()

    with _LOCK:
        div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
        if not div:
            upsert_division(store, project, {"slug": div_slug, "title": div_slug}, actor=actor)
            div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
        regime = (b.get("regime") or div.get("current_regime") or "").strip()[:120]
        existing = store.one(
            "SELECT * FROM league_entries WHERE project=? AND division=? AND name=?",
            (project, div_slug, name),
        )
        prev_ref_val = _reference_value(store, project, div_slug, exclude_entry_id=(existing["id"] if existing else None))
        prior_signal = 1 if (b.get("prior_signal") or pval is not None or bool(sec)) else 0
        if want_champ:
            belnap = "T"
        cfg_p = get_loop_config(store, project)
        check_zero_hutter_leak(store, project, texts=(name, note, div_slug, regime), receipt_path=rp, cfg=cfg_p, raise_on_fail=True)
        if belnap == "T" or want_champ:
            from . import coprocessor_axiom as _cax
            eff_rp_ax = rp or (existing["receipt_path"] if existing else "")
            eff_jid_ax = jid or (existing["job_id"] if existing else "")
            eff_aid_ax = aid or (existing["attest_id"] if existing else "")
            ax_robj, _ = _read_receipt_json(eff_rp_ax) if eff_rp_ax else (None, "")
            _cax.enforce_promotion_gate(
                store, project, division=div_slug, name=name,
                receipt_path=eff_rp_ax, attest_id=eff_aid_ax, job_id=eff_jid_ax,
                axiom_cert_id=(b.get("axiom_cert_id") or b.get("axiom_cert") or ""),
                receipt_obj=ax_robj, raise_on_fail=True,
            )
        div_meta_p = _json_loads(div.get("metadata_json"), {}) if div else {}
        strict_promo = bool(cfg_p.get("strict_monotonic_promote") or div_meta_p.get("strict_monotonic"))
        if strict_promo and (belnap == "T" or want_champ):
            eff_rp = rp or (existing["receipt_path"] if existing else "")
            eff_rsha = rsha or (existing["receipt_sha256"] if existing else "")
            eff_jid = jid or (existing["job_id"] if existing else "")
            eff_aid = aid or (existing["attest_id"] if existing else "")
            eff_val = pval if ("primary_value" in b or "value" in b) else (existing["primary_value"] if existing else None)
            ev = _evaluate_monotonic_gates(
                store, project, div, primary_value=eff_val, job_id=eff_jid, attest_id=eff_aid,
                receipt_path=eff_rp, receipt_sha256=eff_rsha,
                exclude_entry_id=(existing["id"] if existing else None), cfg=cfg_p,
            )
            if not ev["ok"]:
                raise ValueError("STRICT_PROMOTE_BLOCK: " + "; ".join(ev["reasons"]))
            if pval is None and ev["primary_value"] is not None:
                pval = ev["primary_value"]
        if belnap == "T" and want_champ and not (rp or rsha or jid or aid or (existing and _has_receipt(existing))):
            raise ValueError("CHAMPION_REQUIRES_RECEIPT: Trusted Champion [T] requires receipt_path, receipt_sha256, job_id, or attest_id")

        if existing:
            merged_sec = _json_loads(existing.get("secondary_json"), {})
            # Replacement receipt omitting `decision_reversal` must clear any stale triggered=true flag
            if (rp or rsha or jid or aid) and "decision_reversal" not in sec:
                merged_sec.pop("decision_reversal", None)
            merged_sec.update(sec)
            new_rp = rp or existing["receipt_path"]
            new_rsha = rsha or existing["receipt_sha256"]
            new_jid = jid or existing["job_id"]
            new_aid = aid or existing["attest_id"]
            new_pval = pval if ("primary_value" in b or "value" in b) else existing["primary_value"]
            new_obs = int(existing["obs_count"] or 0) + (1 if (pval is not None or rp or rsha or jid or aid) else 0)
            new_prior = 1 if (existing["prior_signal"] or prior_signal) else 0
            new_scout_status = "" if belnap != "F" else existing["scout_status"]
            new_scout_regime = "" if belnap != "F" else existing["scout_regime"]
            store.x(
                "UPDATE league_entries SET belnap=?, obs_count=?, primary_value=?, secondary_json=?, "
                "receipt_path=?, receipt_sha256=?, job_id=?, attest_id=?, regime=?, prior_signal=?, "
                "scout_status=?, scout_regime=?, note=?, actor=?, updated_at=? WHERE id=?",
                (belnap, new_obs, new_pval, json.dumps(merged_sec, sort_keys=True),
                 new_rp, new_rsha, new_jid, new_aid, regime or existing["regime"], new_prior,
                 new_scout_status, new_scout_regime, note or existing["note"], actor, ts, existing["id"]),
            )
            eid = existing["id"]
            from_st = existing["belnap"]
        else:
            eid = f"lg-{secrets.token_hex(4)}"
            obs0 = 1 if (pval is not None or rp or rsha or jid or aid) else 0
            store.x(
                "INSERT INTO league_entries(id,project,division,name,belnap,is_champion,pending_action,obs_count,"
                "delay_until_obs,primary_value,secondary_json,shadow_json,receipt_path,receipt_sha256,job_id,"
                "attest_id,regime,prior_signal,scout_status,scout_regime,note,actor,created_at,updated_at) "
                "VALUES(?,?,?,?,?,0,'',?,0,?,?,'{}',?,?,?,?,?,?,'','',?,?,?,?)",
                (eid, project, div_slug, name, belnap, obs0, pval, json.dumps(sec, sort_keys=True),
                 rp, rsha, jid, aid, regime, prior_signal, note, actor, ts, ts),
            )
            from_st = "EMPTY"

        if want_champ:
            _set_champion(store, project, div_slug, eid, actor=actor)
        elif existing and existing["is_champion"] and belnap != "T":
            store.x("UPDATE league_entries SET is_champion=0 WHERE id=?", (eid,))
            if div.get("trusted_champion_id") == eid:
                store.x("UPDATE league_divisions SET trusted_champion_id='', updated_at=? WHERE id=?", (ts, div["id"]))

        _recompute_deltas(store, project, div_slug)
        _log_event(store, project, div_slug, eid, "entry_upsert", from_state=from_st, to_state=belnap,
                   actor=actor, detail={"name": name, "value": pval, "champion": want_champ, "regime": regime})
        row = store.one("SELECT * FROM league_entries WHERE id=?", (eid,))
        div2 = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
        bird_res = _maybe_dispatch_bird(store, project, row, div2, b, prev_ref_val=prev_ref_val, actor=actor)
        poker_res = _record_poker_observation(
            store, project, div2, row, prev_ref_val=prev_ref_val,
            is_rejection=(belnap == "F"), eta_hyp=b.get("eta_hyp"), actor=actor,
        )
    out = _entry_view(row, div2)
    if bird_res is not None:
        out["bird_dispatch"] = bird_res
    if poker_res:
        out["poker_event"] = poker_res
    return out


def _set_champion(store, project, div_slug, eid, *, actor="owner"):
    ts = now()
    prev_div = store.one("SELECT trusted_champion_id FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
    prev_champ = (prev_div or {}).get("trusted_champion_id") or ""
    store.x("UPDATE league_entries SET is_champion=0 WHERE project=? AND division=? AND id<>?", (project, div_slug, eid))
    store.x("UPDATE league_entries SET is_champion=1, belnap='T', pending_action='', scout_status='', scout_regime='', updated_at=? WHERE id=?",
            (ts, eid))
    store.x("UPDATE league_divisions SET trusted_champion_id=?, updated_at=? WHERE project=? AND slug=?",
            (eid, ts, project, div_slug))
    _log_event(store, project, div_slug, eid, "champion_set", to_state="T:CHAMP", actor=actor)
    if prev_champ and prev_champ != eid:
        erow = store.one("SELECT name FROM league_entries WHERE id=?", (eid,))
        base_tag = f"champ:{div_slug}:{(erow or {}).get('name') or eid}"
        _auto_rebase_pockets_locked(store, project, base_tag, division=div_slug, exclude_entry_id=eid, actor=actor)


def _get_entry_scoped(store, project, eid):
    ensure_schema(store)
    row = store.one("SELECT * FROM league_entries WHERE id=?", (eid,))
    if not row:
        raise LookupError(f"unknown league entry {eid!r}")
    if project and row["project"] != project:
        raise PermissionError(f"league entry {eid!r} belongs to project {row['project']!r}, not {project!r}")
    div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (row["project"], row["division"]))
    return row, div


def observe_entry(store, project, eid, b, *, actor="owner"):
    """Record a fresh host/receipt observation on an entry (advances obs_count toward clearing Belnap [B] delay).

    If called on a `SCOUT_ELIGIBLE` [F] arm with a new regime, opens a bounded re-probe in state [U] under the new
    regime without overwriting the division's Trusted Champion [T].
    """
    pval = _norm_float(b.get("primary_value") if "primary_value" in b else b.get("value"), "value")
    sec_in = dict(b.get("secondary") if isinstance(b.get("secondary"), dict) else {})
    if b.get("tags") is not None:
        sec_in["tags"] = _norm_tags(b.get("tags"))
    rp, rsha, jid, aid, sec = _verify_receipt_links(
        store,
        receipt_path=b.get("receipt_path") or b.get("receipt") or "",
        receipt_sha256=b.get("receipt_sha256") or b.get("sha256") or "",
        job_id=b.get("job_id") or b.get("job") or "",
        attest_id=b.get("attest_id") or b.get("attest") or "",
        secondary=sec_in,
    )
    note = (b.get("note") or "").strip()[:600]
    ts = now()
    with _LOCK:
        row, div = _get_entry_scoped(store, project, eid)
        prev_ref_val = _reference_value(store, row["project"], row["division"], exclude_entry_id=eid)
        merged_sec = _json_loads(row.get("secondary_json"), {})
        merged_sec.update(sec)
        new_obs = int(row["obs_count"] or 0) + 1
        new_pval = pval if ("primary_value" in b or "value" in b) else row["primary_value"]
        new_rp = rp or row["receipt_path"]
        new_rsha = rsha or row["receipt_sha256"]
        new_jid = jid or row["job_id"]
        new_aid = aid or row["attest_id"]
        new_regime = (b.get("regime") or "").strip()[:120] or row["regime"] or ((div or {}).get("current_regime") or "")
        new_belnap = row["belnap"]
        new_scout_status = row["scout_status"]
        new_scout_regime = row["scout_regime"]
        # Bird-revisit bounded re-probe: observing a SCOUT_ELIGIBLE [F] arm in a shifted regime moves it to [U]
        if row["belnap"] == "F" and (
            row["scout_status"] == "SCOUT_ELIGIBLE"
            or (new_regime and row["regime"] and new_regime != row["regime"])
        ):
            new_belnap = "U"
            new_scout_status = "SCOUT_ACTIVE"
            new_scout_regime = new_regime
        new_prior = 1 if (row["prior_signal"] or new_pval is not None or bool(sec)) else 0
        store.x(
            "UPDATE league_entries SET belnap=?, obs_count=?, primary_value=?, secondary_json=?, "
            "receipt_path=?, receipt_sha256=?, job_id=?, attest_id=?, regime=?, prior_signal=?, "
            "scout_status=?, scout_regime=?, note=?, actor=?, updated_at=? WHERE id=?",
            (new_belnap, new_obs, new_pval, json.dumps(merged_sec, sort_keys=True),
             new_rp, new_rsha, new_jid, new_aid, new_regime, new_prior,
             new_scout_status, new_scout_regime, note or row["note"], actor, ts, eid),
        )
        _recompute_deltas(store, row["project"], row["division"])
        _log_event(store, row["project"], row["division"], eid, "observe",
                   from_state=row["belnap"], to_state=new_belnap, actor=actor,
                   detail={"obs_count": new_obs, "value": new_pval, "regime": new_regime, "note": note})
        row2, div2 = _get_entry_scoped(store, project, eid)
        bird_res = _maybe_dispatch_bird(store, row["project"], row2, div2, b, prev_ref_val=prev_ref_val, actor=actor)
        poker_res = _record_poker_observation(
            store, row["project"], div2, row2, prev_ref_val=prev_ref_val,
            is_rejection=(row2["belnap"] == "F"), eta_hyp=b.get("eta_hyp"), actor=actor,
        )
    out = _entry_view(row2, div2)
    if bird_res is not None:
        out["bird_dispatch"] = bird_res
    if poker_res:
        out["poker_event"] = poker_res
    return out


def promote_entry(store, project, eid, b, *, actor="owner"):
    """Promote an entry toward [T] (and optionally Trusted Champion) with Belnap 1-turn observation delay.

    - First call on [U] with delay_obs >= 1 (unless immediate=True): transitions U -> B (pending_action='promote',
      delay_until_obs = obs_count + delay_obs).
    - Once in [B] and obs_count >= delay_until_obs (or immediate=True): completes B -> T (requires a receipt when
      setting Trusted Champion or filling a milestone slot).
    """
    rp, rsha, jid, aid, sec = _verify_receipt_links(
        store,
        receipt_path=b.get("receipt_path") or b.get("receipt") or "",
        receipt_sha256=b.get("receipt_sha256") or b.get("sha256") or "",
        job_id=b.get("job_id") or b.get("job") or "",
        attest_id=b.get("attest_id") or b.get("attest") or "",
        secondary=b.get("secondary") if isinstance(b.get("secondary"), dict) else {},
    )
    want_champ = bool(b.get("champion") or b.get("is_champion"))
    immediate = bool(b.get("immediate"))
    pval = _norm_float(b.get("primary_value") if "primary_value" in b else b.get("value"), "value")
    note = (b.get("note") or "").strip()[:600]
    ts = now()

    with _LOCK:
        row, div = _get_entry_scoped(store, project, eid)
        prev_ref_val = _reference_value(store, row["project"], row["division"], exclude_entry_id=eid)
        delay_obs = int((div or {}).get("delay_obs") if div and div.get("delay_obs") is not None else 1)
        merged_sec = _json_loads(row.get("secondary_json"), {})
        merged_sec.update(sec)
        new_rp = rp or row["receipt_path"]
        new_rsha = rsha or row["receipt_sha256"]
        new_jid = jid or row["job_id"]
        new_aid = aid or row["attest_id"]
        new_pval = pval if ("primary_value" in b or "value" in b) else row["primary_value"]
        has_new_obs = bool(pval is not None or rp or rsha or jid or aid)
        obs_count = int(row["obs_count"] or 0) + (1 if has_new_obs else 0)

        need_receipt = want_champ or ((div or {}).get("kind") == "milestone")
        if need_receipt and not (new_rp or new_rsha or new_jid or new_aid):
            raise ValueError("PROMOTE_REQUIRES_RECEIPT: promoting Trusted Champion or milestone requires receipt_path, receipt_sha256, job_id, or attest_id")

        cfg_p = get_loop_config(store, row["project"])
        check_zero_hutter_leak(store, row["project"], texts=(row["name"], note), receipt_path=new_rp, cfg=cfg_p, raise_on_fail=True)
        from . import coprocessor_axiom as _cax
        ax_robj, _ = _read_receipt_json(new_rp) if new_rp else (None, "")
        _cax.enforce_promotion_gate(
            store, row["project"], division=row["division"], name=row["name"],
            receipt_path=new_rp, attest_id=new_aid, job_id=new_jid,
            axiom_cert_id=(b.get("axiom_cert_id") or b.get("axiom_cert") or ""),
            receipt_obj=ax_robj, raise_on_fail=True,
        )
        div_meta_p = _json_loads((div or {}).get("metadata_json"), {}) if div else {}
        if bool(cfg_p.get("strict_monotonic_promote") or div_meta_p.get("strict_monotonic")):
            ev = _evaluate_monotonic_gates(
                store, row["project"], div, primary_value=new_pval, job_id=new_jid, attest_id=new_aid,
                receipt_path=new_rp, receipt_sha256=new_rsha, exclude_entry_id=eid, cfg=cfg_p,
            )
            if not ev["ok"]:
                raise ValueError("STRICT_PROMOTE_BLOCK: " + "; ".join(ev["reasons"]))
            if new_pval is None and ev["primary_value"] is not None:
                new_pval = ev["primary_value"]

        delayed = False
        if not immediate and delay_obs > 0:
            if row["belnap"] != "B" or row["pending_action"] != "promote":
                if row["belnap"] != "T":
                    until = obs_count + delay_obs
                    store.x(
                        "UPDATE league_entries SET belnap='B', pending_action='promote', obs_count=?, delay_until_obs=?, "
                        "primary_value=?, secondary_json=?, receipt_path=?, receipt_sha256=?, job_id=?, attest_id=?, "
                        "note=?, actor=?, updated_at=? WHERE id=?",
                        (obs_count, until, new_pval, json.dumps(merged_sec, sort_keys=True),
                         new_rp, new_rsha, new_jid, new_aid, note or row["note"], actor, ts, eid),
                    )
                    delayed = True
            elif obs_count < int(row["delay_until_obs"] or 0):
                store.x(
                    "UPDATE league_entries SET obs_count=?, primary_value=?, secondary_json=?, receipt_path=?, "
                    "receipt_sha256=?, job_id=?, attest_id=?, note=?, actor=?, updated_at=? WHERE id=?",
                    (obs_count, new_pval, json.dumps(merged_sec, sort_keys=True),
                     new_rp, new_rsha, new_jid, new_aid, note or row["note"], actor, ts, eid),
                )
                delayed = True

        if delayed:
            _recompute_deltas(store, row["project"], row["division"])
            row2, div2 = _get_entry_scoped(store, project, eid)
            _log_event(store, row["project"], row["division"], eid, "promote_delayed",
                       from_state=row["belnap"], to_state="B", actor=actor,
                       detail={"obs_count": row2["obs_count"], "delay_until_obs": row2["delay_until_obs"],
                               "want_champion": want_champ})
            return {
                "entry": _entry_view(row2, div2),
                "delayed": True,
                "message": (f"1-turn Belnap delay armed ([B:promote]): obs={row2['obs_count']}/{row2['delay_until_obs']}. "
                            f"Record a confirming observation (`sb league observe {eid}` or `promote` with fresh receipt) to finalize [T]."),
            }

        store.x(
            "UPDATE league_entries SET belnap='T', pending_action='', obs_count=?, delay_until_obs=0, "
            "primary_value=?, secondary_json=?, receipt_path=?, receipt_sha256=?, job_id=?, attest_id=?, "
            "scout_status='', scout_regime='', note=?, actor=?, updated_at=? WHERE id=?",
            (obs_count, new_pval, json.dumps(merged_sec, sort_keys=True),
             new_rp, new_rsha, new_jid, new_aid, note or row["note"], actor, ts, eid),
        )
        if want_champ:
            _set_champion(store, row["project"], row["division"], eid, actor=actor)
        _recompute_deltas(store, row["project"], row["division"])
        _log_event(store, row["project"], row["division"], eid, "promote_final",
                   from_state=row["belnap"], to_state="T:CHAMP" if want_champ else "T", actor=actor,
                   detail={"immediate": immediate, "champion": want_champ})
        row2, div2 = _get_entry_scoped(store, project, eid)
        bird_res = _maybe_dispatch_bird(store, row["project"], row2, div2, b, prev_ref_val=prev_ref_val, actor=actor)
        poker_res = _record_poker_observation(
            store, row["project"], div2, row2, prev_ref_val=prev_ref_val,
            is_rejection=False, eta_hyp=b.get("eta_hyp"), actor=actor,
        )
    res_out = {"entry": _entry_view(row2, div2), "delayed": False}
    if bird_res is not None:
        res_out["bird_dispatch"] = bird_res
    if poker_res:
        res_out["poker_event"] = poker_res
    return res_out


def publish_check(store, project, *, repo_path="", receipt_path="", attest_id="", name="", argv=(), axiom_cert_id=""):
    """Deterministic fail-closed pre-publish gate before any HF upload or GitHub push on public Atlas repos."""
    ensure_schema(store)
    cfg = get_loop_config(store, project)
    reasons = []
    checks = []
    allow_pub = bool(cfg.get("publish_allow_public"))
    checks.append({"gate": "publish_allow_public", "ok": allow_pub})
    if not allow_pub:
        reasons.append(f"publish_allow_public=false on project {project!r}")

    # 1. Passing sb attest check (when require_attest_promote is enabled)
    aid = (attest_id or "").strip()
    if cfg.get("require_attest_promote"):
        arow = store.one("SELECT id, ok FROM attests WHERE id=?", (aid,)) if aid else None
        att_ok = bool(arow and arow["ok"])
        checks.append({"gate": "attest", "ok": att_ok, "attest_id": aid})
        if not att_ok:
            reasons.append(f"PUBLIC_PUBLISH_REQUIRES_ATTEST: attest {aid!r} missing or ok=0")

    # 2. Brine-hard nogoods (e.g., Ergo/Kimi defer + unpaired requants)
    ng = check_launch_nogoods(store, project, name=name or os.path.basename(repo_path or receipt_path or "publish"), argv=list(argv or ()))
    ng_ok = not ng["blocked"]
    checks.append({"gate": "brine_nogoods", "ok": ng_ok, "blocked": [n["id"] for n in ng["blocked"]]})
    if not ng_ok:
        reasons.append("LEAGUE_NOGOOD_BLOCK: " + "; ".join(f"[{n['id']}] {n['rule']}" for n in ng["blocked"]))

    # 3. Held Jan-7 private assets, Zero-Hutter-leak, and Home-path leak across receipt + git outgoing files
    rp = (receipt_path or "").strip()
    repo = (repo_path or "").strip()
    outgoing = _git_outgoing_files(repo) if repo else []
    outgoing_abs = [os.path.join(repo, f) for f in outgoing if os.path.isfile(os.path.join(repo, f))]
    # Scan only small text-like files (<= 256 KiB) in outgoing git diff to stay fast
    scan_files = []
    if rp and os.path.isfile(rp):
        scan_files.append(rp)
    for fp in outgoing_abs[:60]:
        try:
            if os.path.getsize(fp) <= 256 * 1024:
                scan_files.append(fp)
        except OSError:
            pass

    held_hits = _scan_held_private_assets(
        texts=[name, " ".join(str(a) for a in (argv or ())), repo, *outgoing],
        file_paths=scan_files,
    )
    checks.append({"gate": "jan7_private_hold_assets", "ok": not held_hits, "hits": held_hits})
    if held_hits:
        reasons.append(f"JAN7_PRIVATE_HOLD_ASSET_BLOCK: {', '.join(held_hits[:6])}")

    zh_texts = [name, " ".join(str(a) for a in (argv or ())), *outgoing]
    zh_hits = set()
    for t in zh_texts:
        zh_hits.update(_scan_hutter_text(t))
    for fp in scan_files:
        zr = check_zero_hutter_leak(store, project, receipt_path=fp, cfg=cfg, raise_on_fail=False)
        zh_hits.update(zr.get("hits") or ())
    zh_ok = (not cfg.get("zero_hutter_guard")) or (not zh_hits)
    checks.append({"gate": "zero_hutter_leak", "ok": zh_ok, "hits": sorted(zh_hits)})
    if not zh_ok:
        reasons.append(f"ZERO_HUTTER_LEAK_BLOCK: {', '.join(sorted(zh_hits)[:6])}")

    hl = check_home_path_leak(file_paths=scan_files, raise_on_fail=False)
    checks.append({"gate": "home_path_leak", "ok": hl["ok"], "hits": hl["hits"]})
    if not hl["ok"]:
        reasons.append(f"HOME_PATH_LEAK_BLOCK: {', '.join(hl['hits'][:6])}")

    from . import coprocessor_axiom as _cax
    cax_pub = _cax.enforce_publish_gate(
        store, project, name=name, argv=argv, repo_path=repo,
        receipt_path=rp, attest_id=aid, axiom_cert_id=axiom_cert_id, outgoing=outgoing,
    )
    checks.append(cax_pub)
    if not cax_pub["ok"]:
        reasons.extend(cax_pub["reasons"])

    return {
        "ok": len(reasons) == 0,
        "project": project,
        "repo_path": repo,
        "outgoing_files_checked": len(outgoing),
        "checks": checks,
        "reasons": reasons,
    }


def list_publish_events(store, project, *, limit=30):
    """Return recent deterministic post-ingest publish events for `project`."""
    ensure_schema(store)
    rows = store.q(
        "SELECT * FROM league_publish_events WHERE project=? ORDER BY created_at DESC LIMIT ?",
        (project, max(1, min(int(limit or 30), 200))),
    )
    return {"project": project, "events": [dict(r) for r in rows], "count": len(rows)}


def _trigger_post_ingest_publish(store, project, *, div_slug, entry_id, entry_name, value,
                                 receipt_path, receipt_sha256, job_id, attest_id, regime,
                                 cfg, hub=None):
    """Deterministically trigger or record a clean public HF+GitHub+README+graphics+evidence publish after [T:CHAMP]."""
    if not cfg.get("publish_allow_public"):
        return None
    ts = now()
    pub_id = f"pub-{secrets.token_hex(4)}"
    # Fail-closed safety scan BEFORE triggering any publish hook
    held_hits = _scan_held_private_assets(texts=(div_slug, entry_name, regime), file_paths=(receipt_path,) if receipt_path else ())
    hl = check_home_path_leak(file_paths=(receipt_path,) if (receipt_path and os.path.isfile(receipt_path)) else (), raise_on_fail=False)
    from . import coprocessor_axiom as _cax
    cax_pub = _cax.enforce_publish_gate(
        store, project, name=f"{div_slug} {entry_name}", receipt_path=receipt_path, attest_id=attest_id,
    )
    block_reasons = []
    if held_hits:
        block_reasons.append(f"JAN7_PRIVATE_HOLD_ASSET_BLOCK({','.join(held_hits[:4])})")
    if not hl["ok"]:
        block_reasons.append(f"HOME_PATH_LEAK_BLOCK({','.join(hl['hits'][:4])})")
    if not cax_pub["ok"]:
        block_reasons.extend(cax_pub["reasons"][:2])
    if block_reasons:
        err = "; ".join(block_reasons)[:300]
        store.x(
            "INSERT INTO league_publish_events(id,project,division,entry_id,entry_name,attest_id,receipt_path,"
            "receipt_sha256,chain_task_id,status,hook_cmd,error,created_at) VALUES(?,?,?,?,?,?,?,?,NULL,'blocked','',?,?)",
            (pub_id, project, div_slug, entry_id, entry_name, attest_id, receipt_path, receipt_sha256, err, ts),
        )
        return {"id": pub_id, "status": "blocked", "error": err, "chain_task_id": None}

    hook_tpl = (cfg.get("publish_hook_cmd") or "").strip()
    hook_pool = (cfg.get("publish_hook_pool") or "devbox_cpu").strip() or "devbox_cpu"
    hook_cwd = (cfg.get("publish_hook_cwd") or "").strip() or (os.path.dirname(receipt_path) if receipt_path else "/tmp")

    # Defense-in-depth recursion guard: never re-dispatch a publish hook for an already-dispatched receipt SHA-256
    if receipt_sha256:
        dup = store.one(
            "SELECT id, chain_task_id FROM league_publish_events "
            "WHERE project=? AND division=? AND receipt_sha256=? AND status='dispatched' ORDER BY created_at DESC LIMIT 1",
            (project, div_slug, receipt_sha256),
        )
        if dup:
            return {"id": dup["id"], "status": "already_dispatched", "chain_task_id": dup["chain_task_id"]}

    if hook_tpl and hub is not None:
        fmt_vars = {
            "project": project, "division": div_slug, "entry_id": entry_id, "name": entry_name,
            "value": "" if value is None else f"{value:g}",
            "receipt": receipt_path or "", "sha256": receipt_sha256 or "",
            "job_id": job_id or "", "attest_id": attest_id or "", "regime": regime or "",
        }
        try:
            raw_tokens = shlex.split(hook_tpl)
            argv = [tok.format(**fmt_vars) for tok in raw_tokens]
            from . import chains as _chains
            safe_slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"pub-{div_slug}-{entry_name}")[:38].strip("-") or pub_id
            ct = _chains.add(hub, {
                "pool": hook_pool, "name": safe_slug, "project": project, "agent": "system",
                "cwd": hook_cwd if hook_cwd.startswith("/") else "/tmp",
                "argv": argv, "threads": 2, "mem_mib": 4096, "hours": 1.0, "priority": 10,
                "division": div_slug, "regime": regime,
                "receipt_path": receipt_path, "attest_id": attest_id,
                "auto_ingest": False, "is_publish_hook": True,
                "_host_publish_trigger": True,
            }, is_owner=True)
            tid = ct["id"]
            store.x(
                "INSERT INTO league_publish_events(id,project,division,entry_id,entry_name,attest_id,receipt_path,"
                "receipt_sha256,chain_task_id,status,hook_cmd,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,'dispatched',?,'',?)",
                (pub_id, project, div_slug, entry_id, entry_name, attest_id, receipt_path, receipt_sha256, tid, hook_tpl[:300], ts),
            )
            _log_event(store, project, div_slug, entry_id, "publish_dispatched", to_state="DISPATCHED",
                       actor="system", detail={"publish_id": pub_id, "chain_task_id": tid, "pool": hook_pool})
            return {"id": pub_id, "status": "dispatched", "chain_task_id": tid, "pool": hook_pool, "argv": argv}
        except Exception as e:
            err = str(e)[:300]
            store.x(
                "INSERT INTO league_publish_events(id,project,division,entry_id,entry_name,attest_id,receipt_path,"
                "receipt_sha256,chain_task_id,status,hook_cmd,error,created_at) VALUES(?,?,?,?,?,?,?,?,NULL,'error',?,?,?)",
                (pub_id, project, div_slug, entry_id, entry_name, attest_id, receipt_path, receipt_sha256, hook_tpl[:300], err, ts),
            )
            return {"id": pub_id, "status": "error", "error": err, "chain_task_id": None}

    # No publish_hook_cmd wired yet (or offline call without hub): record PUBLISH_READY + emit immediate Host poke
    store.x(
        "INSERT INTO league_publish_events(id,project,division,entry_id,entry_name,attest_id,receipt_path,"
        "receipt_sha256,chain_task_id,status,hook_cmd,error,created_at) VALUES(?,?,?,?,?,?,?,?,NULL,'ready',?,'',?)",
        (pub_id, project, div_slug, entry_id, entry_name, attest_id, receipt_path, receipt_sha256, hook_tpl[:300], ts),
    )
    summary = (
        f"[PUBLISH_ELEMENT_READY] {project}/{div_slug}: {entry_name} ({entry_id}, val={value}, att={attest_id or '-'}, "
        f"sha={receipt_sha256[:12]}) cleared Host fail-closed gates. Execute clean public HF+GitHub+README+graphics+evidence "
        f"publish (or set `--publish-hook` on `sb league loop set` for zero-touch Host chain dispatch on devbox_cpu)."
    )
    _enqueue_poke(
        store, project, division=div_slug, kind="PUBLISH_ELEMENT_READY",
        poke_key=f"publish:{project}:{entry_id}:{receipt_sha256[:12]}",
        summary=summary, severity="action",
        detail={"publish_id": pub_id, "entry_id": entry_id, "attest_id": attest_id,
                "receipt_path": receipt_path, "receipt_sha256": receipt_sha256},
    )
    return {"id": pub_id, "status": "ready", "chain_task_id": None}


def host_ingest_receipt(store, project, b, *, actor="system", hub=None):
    """Zero-LLM / zero-human deterministic Host closeout, monotonic champion promotion, and auto-Brine nogood ingestion.

    Hub evaluates `job_id` (must be finished + exit 0), `attest_id` (when required), Host-read `receipt_path`
    (SHA-256, hard gates, parity, `err <= max_err`, zero-Hutter, Jan-7 private hold), and monotonic non-regression
    against the division's Trusted Champion.
      - PASS -> promotes to `[T:CHAMP]`, logs job closeout (`receipt`), clears Sutton plateau streak.
      - FAIL -> records `[F]` (never touches `[T]`), writes Brine nogood (`brine_hard=1` on hard-gate/exit!=0/leak/err
                failures; regime-scoped `brine_hard=0` on clean non-monotonic regression), logs closeout (`nogood`),
                and advances Sutton plateau streak (arming `sutton_locked_regime` when saturated).
    """
    ensure_schema(store)
    div_slug = _norm_slug(b.get("division"), "division")
    name = (b.get("name") or "").strip()[:140]
    if not name:
        raise ValueError("name is required for host_ingest_receipt")
    rp = (b.get("receipt_path") or b.get("receipt") or "").strip()
    rsha_in = (b.get("receipt_sha256") or b.get("sha256") or "").strip().lower()
    jid = (b.get("job_id") or b.get("job") or "").strip()
    aid = (b.get("attest_id") or b.get("attest") or "").strip()
    pval_in = _norm_float(b.get("primary_value") if "primary_value" in b else b.get("value"), "value")
    note = (b.get("note") or "").strip()[:600]
    ts = now()

    with _LOCK:
        div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
        if not div:
            upsert_division(store, project, {"slug": div_slug, "title": div_slug}, actor=actor)
            div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
        regime = (b.get("regime") or div.get("current_regime") or "").strip()[:120]
        existing = store.one(
            "SELECT * FROM league_entries WHERE project=? AND division=? AND name=?",
            (project, div_slug, name),
        )
        prev_ref_val = _reference_value(store, project, div_slug, exclude_entry_id=(existing["id"] if existing else None))
        cfg = get_loop_config(store, project)
        ev = _evaluate_monotonic_gates(
            store, project, div,
            primary_value=pval_in, job_id=jid, attest_id=aid,
            receipt_path=rp, receipt_sha256=rsha_in,
            exclude_entry_id=(existing["id"] if existing else None), cfg=cfg,
        )
        from . import coprocessor_axiom as _cax
        rcpt_obj = ev.get("receipt") if isinstance(ev.get("receipt"), dict) else (ev.get("receipt_obj") if isinstance(ev.get("receipt_obj"), dict) else {})
        ax_chk = _cax.enforce_promotion_gate(
            store, project, division=div_slug, name=name,
            receipt_path=rp, attest_id=aid, job_id=jid,
            axiom_cert_id=(b.get("axiom_cert_id") or b.get("axiom_cert") or ""),
            receipt_obj=rcpt_obj, raise_on_fail=False,
        )
        if not ax_chk["ok"]:
            ev["ok"] = False
            ev["hard_failure"] = True
            ev["reasons"] = list(ev.get("reasons") or []) + list(ax_chk["reasons"])
        rsha = _sha256_file(rp) if (rp and os.path.isfile(rp)) else rsha_in
        eff_val = ev["primary_value"] if ev["primary_value"] is not None else pval_in
        sec = dict(b.get("secondary") if isinstance(b.get("secondary"), dict) else {})
        for rk in (
            "input_key", "harness_key", "missing_ref_job", "awaiting_ref_job", "ref_status", "ref_verified",
            "reference", "reference_id", "control_ref", "horizon", "family", "variant", "arm",
            "raw_delta", "raw_bytes_delta", "raw_gain", "priced_delta", "priced_2xs_delta",
            "net_priced_delta", "rent_adjusted_delta", "price_status", "priced_complete", "raw_only",
            "decode_status", "decode_pending", "decode_verified",
            "tail_delta", "last_interval_delta", "rebound_delta",
            "evaluation_family", "dataset_cohort", "metric_unit", "metric_direction", "shortlist_id", "full_menu_id",
            "scale_order", "scale_key", "full_scoped_comparison", "receipt_id",
            "shortlist_misses", "strictly_lost_decisions", "witness_ref",
            "gross_total_cost", "total_cost", "gross_excluded_choice_cost", "excluded_choice_cost",
            "paid_total_cost", "paid_excluded_choice_cost", "cost_unit",
        ):
            if rk in rcpt_obj and rk not in sec:
                sec[rk] = rcpt_obj[rk]
        if isinstance(rcpt_obj.get("decision_reversal"), dict) and "decision_reversal" not in sec:
            try:
                _dr_raw = rcpt_obj["decision_reversal"]
                _scan_advisory_boundaries(_dr_raw, path="decision_reversal")
                if len(json.dumps(_dr_raw, sort_keys=True, default=str).encode("utf-8")) <= 2048:
                    sec["decision_reversal"] = _dr_raw
            except Exception:
                pass
        sec["host_ingest"] = {"ok": ev["ok"], "hard_failure": ev["hard_failure"], "reasons": ev["reasons"][:8]}
        if jid:
            jrow = store.one("SELECT state, host, exit_code FROM jobs WHERE id=?", (jid,))
            if jrow:
                sec["job_state"] = jrow["state"]
                sec["job_exit_code"] = jrow["exit_code"]
                if jrow.get("host"):
                    sec["job_host"] = jrow["host"]

        passed = bool(ev["ok"])
        belnap = "T" if passed else "F"
        final_note = note or ("HOST_INGEST PASS" if passed else ("HOST_INGEST REJECT: " + "; ".join(ev["reasons"][:4])))[:600]
        if existing:
            eid = existing["id"]
            merged_sec = _json_loads(existing.get("secondary_json"), {})
            # Replacement receipt omitting `decision_reversal` clears any stale triggered=true flag
            if "decision_reversal" not in sec:
                merged_sec.pop("decision_reversal", None)
            merged_sec.update(sec)
            new_obs = int(existing["obs_count"] or 0) + 1
            store.x(
                "UPDATE league_entries SET belnap=?, obs_count=?, primary_value=?, secondary_json=?, "
                "receipt_path=?, receipt_sha256=?, job_id=?, attest_id=?, regime=?, prior_signal=?, "
                "scout_status='', scout_regime='', note=?, actor=?, updated_at=? WHERE id=?",
                (belnap, new_obs, eff_val, json.dumps(merged_sec, sort_keys=True),
                 rp or existing["receipt_path"], rsha or existing["receipt_sha256"],
                 jid or existing["job_id"], aid or existing["attest_id"],
                 regime or existing["regime"], 1 if eff_val is not None else int(existing["prior_signal"] or 0),
                 final_note, actor, ts, eid),
            )
            from_st = existing["belnap"]
        else:
            eid = f"lg-{secrets.token_hex(4)}"
            store.x(
                "INSERT INTO league_entries(id,project,division,name,belnap,is_champion,pending_action,obs_count,"
                "delay_until_obs,primary_value,secondary_json,shadow_json,receipt_path,receipt_sha256,job_id,"
                "attest_id,regime,prior_signal,scout_status,scout_regime,note,actor,created_at,updated_at) "
                "VALUES(?,?,?,?,?,0,'',1,0,?,?,'{}',?,?,?,?,?,?,'','',?,?,?,?)",
                (eid, project, div_slug, name, belnap, eff_val, json.dumps(sec, sort_keys=True),
                 rp, rsha, jid, aid, regime, 1 if eff_val is not None else 0, final_note, actor, ts, ts),
            )
            from_st = "EMPTY"

        nogood_rec = None
        promoted = False
        publish_res = None
        if passed:
            _set_champion(store, project, div_slug, eid, actor=actor)
            promoted = True
            _log_event(store, project, div_slug, eid, "host_ingest_promote",
                       from_state=from_st, to_state="T:CHAMP", actor=actor,
                       detail={"job_id": jid, "attest_id": aid, "value": eff_val, "receipt_sha256": rsha[:16]})
            publish_res = _trigger_post_ingest_publish(
                store, project, div_slug=div_slug, entry_id=eid, entry_name=name, value=eff_val,
                receipt_path=rp, receipt_sha256=rsha, job_id=jid, attest_id=aid, regime=regime,
                cfg=cfg, hub=hub,
            )
        else:
            # Never overwrite an existing Trusted Champion on failure; record deterministic Brine nogood automatically
            rule_txt = f"HOST_REJECT {name}: {'; '.join(ev['reasons'][:3])}"[:380]
            pat = (b.get("nogood_pattern") or re.escape(name))[:240]
            nogood_rec = add_nogood(store, project, {
                "division": div_slug,
                "entry_id": eid,
                "rule": rule_txt,
                "match_pattern": pat,
                "regime_scope": "" if ev["hard_failure"] else regime,
                "brine_hard": bool(ev["hard_failure"]),
                "evidence": jid or rp or eid,
            }, actor=actor)
            _log_event(store, project, div_slug, eid, "host_ingest_reject",
                       from_state=from_st, to_state="F", actor=actor,
                       detail={"job_id": jid, "hard_failure": ev["hard_failure"], "reasons": ev["reasons"][:6],
                               "nogood_id": nogood_rec["id"]})

        if jid:
            store.x(
                "INSERT INTO league_job_closeouts(job_id,project,status,note,actor,closed_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(job_id) DO UPDATE SET status=excluded.status, note=excluded.note, "
                "actor=excluded.actor, closed_at=excluded.closed_at",
                (jid, project, "receipt" if passed else "nogood", final_note[:300], actor, ts),
            )

        _recompute_deltas(store, project, div_slug)
        row2 = store.one("SELECT * FROM league_entries WHERE id=?", (eid,))
        div2 = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
        bird_res = _maybe_dispatch_bird(store, project, row2, div2, b, prev_ref_val=prev_ref_val, actor=actor) if passed else None
        poker_res = _record_poker_observation(
            store, project, div2, row2, prev_ref_val=prev_ref_val,
            is_rejection=(not passed), eta_hyp=b.get("eta_hyp"), actor=actor,
        )
    out = {
        "accepted": passed,
        "promoted": promoted,
        "hard_failure": ev["hard_failure"],
        "reasons": ev["reasons"],
        "entry": _entry_view(row2, div2),
    }
    if nogood_rec is not None:
        out["nogood"] = nogood_rec
    if publish_res is not None:
        out["publish"] = publish_res
    if bird_res is not None:
        out["bird_dispatch"] = bird_res
    if poker_res:
        out["poker_event"] = poker_res
    return out


def reject_entry(store, project, eid, b, *, actor="owner"):
    """Reject an entry toward [F] with Belnap 1-turn observation delay (prevents premature checkpoint kills).

    - First call on [U]/[T] with delay_obs >= 1 (unless immediate=True): transitions to [B:reject] and awaits 1
      additional observation before finalizing [F].
    - Finalizing [F] optionally attaches a regime-scoped (or brine_hard) nogood void rule.
    """
    immediate = bool(b.get("immediate"))
    nogood_rule = (b.get("nogood") or b.get("rule") or "").strip()[:400]
    match_pattern = (b.get("match_pattern") or b.get("pattern") or "").strip()[:200]
    brine_hard = bool(b.get("brine_hard"))
    note = (b.get("note") or "").strip()[:600]
    ts = now()

    with _LOCK:
        row, div = _get_entry_scoped(store, project, eid)
        prev_ref_val = _reference_value(store, row["project"], row["division"], exclude_entry_id=eid)
        delay_obs = int((div or {}).get("delay_obs") if div and div.get("delay_obs") is not None else 1)
        obs_count = int(row["obs_count"] or 0) + (1 if b.get("observation") else 0)
        regime = (b.get("regime") or row.get("regime") or (div or {}).get("current_regime") or "").strip()[:120]

        delayed = False
        if not immediate and delay_obs > 0:
            if row["belnap"] != "B" or row["pending_action"] != "reject":
                if row["belnap"] != "F":
                    until = obs_count + delay_obs
                    store.x(
                        "UPDATE league_entries SET belnap='B', pending_action='reject', obs_count=?, delay_until_obs=?, "
                        "regime=?, note=?, actor=?, updated_at=? WHERE id=?",
                        (obs_count, until, regime, note or row["note"], actor, ts, eid),
                    )
                    delayed = True
            elif obs_count < int(row["delay_until_obs"] or 0):
                delayed = True

        if delayed:
            row2, div2 = _get_entry_scoped(store, project, eid)
            _log_event(store, row["project"], row["division"], eid, "reject_delayed",
                       from_state=row["belnap"], to_state="B", actor=actor,
                       detail={"obs_count": row2["obs_count"], "delay_until_obs": row2["delay_until_obs"], "note": note})
            return {
                "entry": _entry_view(row2, div2),
                "delayed": True,
                "nogood": None,
                "message": (f"1-turn Belnap delay armed ([B:reject]): obs={row2['obs_count']}/{row2['delay_until_obs']}. "
                            f"Record 1 confirming observation (`sb league observe {eid}`) then re-run reject, or pass --immediate for hard failures."),
            }

        was_champ = bool(row.get("is_champion"))
        store.x(
            "UPDATE league_entries SET belnap='F', is_champion=0, pending_action='', delay_until_obs=0, "
            "regime=?, scout_status='', scout_regime='', note=?, actor=?, updated_at=? WHERE id=?",
            (regime, note or row["note"], actor, ts, eid),
        )
        if was_champ and div and div.get("trusted_champion_id") == eid:
            store.x("UPDATE league_divisions SET trusted_champion_id='', updated_at=? WHERE id=?", (ts, div["id"]))
        ng = None
        if nogood_rule:
            ng = add_nogood(store, row["project"], {
                "division": row["division"],
                "entry_id": eid,
                "rule": nogood_rule,
                "match_pattern": match_pattern,
                "regime_scope": regime,
                "brine_hard": brine_hard,
                "evidence": row["attest_id"] or row["job_id"] or row["receipt_path"] or eid,
            }, actor=actor)
        _recompute_deltas(store, row["project"], row["division"])
        _log_event(store, row["project"], row["division"], eid, "reject_final",
                   from_state=row["belnap"], to_state="F", actor=actor,
                   detail={"immediate": immediate, "regime": regime, "nogood_id": (ng or {}).get("id")})
        row2, div2 = _get_entry_scoped(store, project, eid)
        poker_res = _record_poker_observation(
            store, row["project"], div2, row2, prev_ref_val=prev_ref_val,
            is_rejection=True, actor=actor,
        )
    res_out = {"entry": _entry_view(row2, div2), "delayed": False, "nogood": ng}
    if poker_res:
        res_out["poker_event"] = poker_res
    return res_out


def shadow_score_entry(store, project, eid, b, *, actor="owner"):
    """Record a shadow-score evaluation on a vetoed/delayed [B]/[F] arm without altering Trusted Champion [T]."""
    sval = _norm_float(b.get("value") if "value" in b else b.get("primary_value"), "value")
    if sval is None:
        raise ValueError("shadow score requires numeric --value")
    rp, rsha, jid, aid, sec = _verify_receipt_links(
        store,
        receipt_path=b.get("receipt_path") or b.get("receipt") or "",
        receipt_sha256=b.get("receipt_sha256") or b.get("sha256") or "",
        job_id=b.get("job_id") or b.get("job") or "",
        attest_id=b.get("attest_id") or b.get("attest") or "",
        secondary=b.get("secondary") if isinstance(b.get("secondary"), dict) else {},
    )
    note = (b.get("note") or "").strip()[:400]
    ts = now()
    with _LOCK:
        row, div = _get_entry_scoped(store, project, eid)
        champ_val = None
        if div and div.get("trusted_champion_id"):
            cr = store.one("SELECT primary_value FROM league_entries WHERE id=?", (div["trusted_champion_id"],))
            if cr and cr["primary_value"] is not None:
                champ_val = float(cr["primary_value"])
        direction = (div or {}).get("direction") or "min"
        beats_champ = _is_better(sval, champ_val, direction)
        delta = round(sval - champ_val, 6) if champ_val is not None else None
        sh = _json_loads(row.get("shadow_json"), {})
        history = list(sh.get("history") or [])
        rec = {
            "value": sval, "delta_vs_champion": delta, "beats_champion": beats_champ,
            "secondary": sec, "receipt_path": rp, "receipt_sha256": rsha, "job_id": jid,
            "attest_id": aid, "note": note, "actor": actor, "at": ts,
        }
        history.append(rec)
        sh = {
            "latest_value": sval,
            "delta_vs_champion": delta,
            "shadow_recovery": beats_champ,
            "count": len(history),
            "latest_at": ts,
            "history": history[-10:],
        }
        store.x(
            "UPDATE league_entries SET shadow_json=?, prior_signal=1, updated_at=? WHERE id=?",
            (json.dumps(sh, sort_keys=True), ts, eid),
        )
        _log_event(store, row["project"], row["division"], eid, "shadow_score",
                   from_state=row["belnap"], to_state=row["belnap"], actor=actor,
                   detail={"value": sval, "beats_champion": beats_champ, "delta_vs_champion": delta})
        row2, div2 = _get_entry_scoped(store, project, eid)
    return _entry_view(row2, div2)


def add_nogood(store, project, b, *, actor="owner"):
    """Attach a per-division (or project-wide `*`) regime-scoped or brine-hard nogood void rule."""
    ensure_schema(store)
    div = (b.get("division") or "*").strip()
    if div != "*":
        div = _norm_slug(div, "division")
    rule = " ".join((b.get("rule") or b.get("text") or "").split())[:400]
    if not rule:
        raise ValueError("nogood rule text is required")
    pat = (b.get("match_pattern") or b.get("pattern") or "").strip()[:200]
    if pat:
        try:
            re.compile(pat, re.I)
        except re.error as e:
            raise ValueError(f"invalid match_pattern regex: {e}")
    entry_id = (b.get("entry_id") or b.get("entry") or "").strip()
    regime = (b.get("regime_scope") or b.get("regime") or "").strip()[:120]
    brine_hard = 1 if b.get("brine_hard") else 0
    evidence = (b.get("evidence") or "").strip()[:300]
    ts = now()
    with _LOCK:
        if not regime and div != "*":
            drow = store.one("SELECT current_regime FROM league_divisions WHERE project=? AND slug=?", (project, div))
            if drow and drow.get("current_regime"):
                regime = drow["current_regime"]
        # Idempotent dedup on identical active (project, division, rule)
        dup = store.one(
            "SELECT * FROM league_nogoods WHERE project=? AND division=? AND rule=? AND active=1",
            (project, div, rule),
        )
        if dup:
            if pat or regime or brine_hard or evidence or entry_id:
                store.x(
                    "UPDATE league_nogoods SET match_pattern=?, regime_scope=?, brine_hard=?, evidence=?, "
                    "entry_id=?, updated_at=? WHERE id=?",
                    (pat or dup["match_pattern"], regime or dup["regime_scope"],
                     max(brine_hard, int(dup["brine_hard"] or 0)), evidence or dup["evidence"],
                     entry_id or dup["entry_id"], ts, dup["id"]),
                )
            return _nogood_view(store.one("SELECT * FROM league_nogoods WHERE id=?", (dup["id"],)))
        nid = f"ng-{secrets.token_hex(4)}"
        store.x(
            "INSERT INTO league_nogoods(id,project,division,entry_id,rule,match_pattern,regime_scope,"
            "brine_hard,evidence,active,retired_reason,actor,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,1,'',?,?,?)",
            (nid, project, div, entry_id, rule, pat, regime, brine_hard, evidence, actor, ts, ts),
        )
        _log_event(store, project, div, entry_id, "nogood_add", to_state="F:NOGOOD", actor=actor,
                   detail={"nogood_id": nid, "brine_hard": bool(brine_hard), "regime_scope": regime, "pattern": pat})
        row = store.one("SELECT * FROM league_nogoods WHERE id=?", (nid,))
    return _nogood_view(row)


def retire_nogood(store, project, nid, *, reason="", actor="owner"):
    """Retire an active nogood rule (e.g. superseded after regime shift)."""
    ensure_schema(store)
    ts = now()
    with _LOCK:
        row = store.one("SELECT * FROM league_nogoods WHERE id=?", (nid,))
        if not row:
            raise LookupError(f"unknown nogood {nid!r}")
        if project and row["project"] != project:
            raise PermissionError(f"nogood {nid!r} belongs to project {row['project']!r}, not {project!r}")
        store.x(
            "UPDATE league_nogoods SET active=0, retired_reason=?, updated_at=? WHERE id=?",
            ((reason or "").strip()[:300], ts, nid),
        )
        _log_event(store, row["project"], row["division"], row["entry_id"], "nogood_retire",
                   from_state="ACTIVE", to_state="RETIRED", actor=actor, detail={"nogood_id": nid, "reason": reason})
        row2 = store.one("SELECT * FROM league_nogoods WHERE id=?", (nid,))
    return _nogood_view(row2)


def check_launch_nogoods(store, project, *, name="", argv=None, division=None, regime=""):
    """Check active league nogoods for a planned `sb chain add` launch.

    Returns `{blocked: [..], warnings: [..], scout_notices: [..]}`:
    - `brine_hard=1` rules whose `match_pattern` matches `name + argv` ALWAYS land in `blocked`.
    - Regime-scoped (`brine_hard=0`) rules whose `match_pattern` matches:
      - land in `blocked` when inside the same regime (no declared shift away from `regime_scope`),
      - land in `scout_notices` (non-blocking) when the launch or division has shifted to a different regime!
    - Non-pattern project/division nogoods are surfaced concisely in `warnings` (at most 5) when relevant.
    """
    ensure_schema(store)
    if not project:
        return {"blocked": [], "warnings": [], "scout_notices": []}
    haystack = " ".join([str(name or "")] + [str(a) for a in (argv or [])])
    rows = store.q(
        "SELECT * FROM league_nogoods WHERE project=? AND active=1 ORDER BY brine_hard DESC, id ASC",
        (project,),
    )
    if not rows:
        return {"blocked": [], "warnings": [], "scout_notices": []}
    div_regimes = {
        r["slug"]: (r.get("current_regime") or "")
        for r in store.q("SELECT slug, current_regime FROM league_divisions WHERE project=?", (project,))
    }
    req_regime = (regime or "").strip()
    blocked, warnings, scout_notices = [], [], []
    for r in rows:
        if division and r["division"] not in ("*", division):
            continue
        nv = _nogood_view(r)
        pat = nv["match_pattern"]
        if not pat:
            if len(warnings) < 5:
                warnings.append(nv)
            continue
        try:
            matched = bool(re.search(pat, haystack, re.I))
        except re.error:
            matched = pat.lower() in haystack.lower()
        if not matched:
            continue
        if nv["brine_hard"]:
            blocked.append(nv)
            continue
        rscope = nv["regime_scope"]
        active_reg = req_regime or div_regimes.get(nv["division"], "")
        if rscope and active_reg and active_reg != rscope:
            scout_notices.append({**nv, "active_regime": active_reg})
        else:
            blocked.append(nv)
    return {"blocked": blocked, "warnings": warnings, "scout_notices": scout_notices}


def _division_summary(store, div_row):
    rows = store.q(
        "SELECT * FROM league_entries WHERE project=? AND division=? ORDER BY is_champion DESC, id ASC",
        (div_row["project"], div_row["slug"]),
    )
    entries = [_entry_view(r, div_row) for r in rows]
    # Rank order: Trusted Champion first, then T, B, U, SCOUT_ELIGIBLE, F; numeric sort within same tier
    tier = {"T:CHAMP": 0, "T": 1, "B": 2, "U": 3, "F": 5}
    def _sort_key(e):
        if e["is_champion"]:
            t = 0
        elif e["belnap"] == "F" and e["scout_status"] == "SCOUT_ELIGIBLE":
            t = 4
        else:
            t = tier.get(e["belnap"], 6)
        pv = e["primary_value"]
        num = (pv if div_row["direction"] == "min" else -pv) if pv is not None else float("inf")
        return (t, num, e["name"])
    entries.sort(key=_sort_key)
    champ = next((e for e in entries if e["is_champion"]), None)
    is_empty = (len(entries) == 0) or (div_row["kind"] == "milestone" and not any(e["belnap"] == "T" for e in entries))
    counts = {s: sum(1 for e in entries if e["belnap"] == s) for s in BELNAP_STATES}
    scout_n = sum(1 for e in entries if e["belnap"] == "F" and e["scout_status"] == "SCOUT_ELIGIBLE")
    return {
        "id": div_row["id"],
        "project": div_row["project"],
        "slug": div_row["slug"],
        "title": div_row["title"],
        "kind": div_row["kind"],
        "primary_metric": div_row["primary_metric"],
        "direction": div_row["direction"],
        "gate_spec": div_row["gate_spec"],
        "target_value": div_row["target_value"],
        "delay_obs": int(div_row["delay_obs"] if div_row["delay_obs"] is not None else 1),
        "current_regime": div_row.get("current_regime") or "",
        "empty": is_empty,
        "status": "EMPTY" if is_empty else ("TRUSTED" if champ else "ACTIVE"),
        "trusted_champion": champ,
        "counts": {**counts, "SCOUT_ELIGIBLE": scout_n},
        "entries": entries,
        "metadata": _json_loads(div_row.get("metadata_json"), {}),
        "updated_at": div_row["updated_at"],
    }


def view(store, project, *, division=None, include_retired_nogoods=False):
    """Full project league chart: milestones/divisions with explicit EMPTY slots, entries, nogoods, and recent events."""
    ensure_schema(store)
    if division:
        divs = store.q(
            "SELECT * FROM league_divisions WHERE project=? AND slug=? ORDER BY kind DESC, slug ASC",
            (project, division),
        )
    else:
        divs = store.q(
            "SELECT * FROM league_divisions WHERE project=? ORDER BY CASE kind WHEN 'milestone' THEN 0 ELSE 1 END, slug ASC",
            (project,),
        )
    div_views = [_division_summary(store, d) for d in divs]
    ng_sql = "SELECT * FROM league_nogoods WHERE project=?"
    ng_params = [project]
    if division:
        ng_sql += " AND division IN ('*', ?)"
        ng_params.append(division)
    if not include_retired_nogoods:
        ng_sql += " AND active=1"
    ng_sql += " ORDER BY brine_hard DESC, division ASC, id ASC"
    nogoods = [_nogood_view(r) for r in store.q(ng_sql, ng_params)]
    ev_rows = store.q(
        "SELECT * FROM league_events WHERE project=? ORDER BY id DESC LIMIT 15",
        (project,),
    )
    events = [{**r, "detail": _json_loads(r.get("detail_json"), {})} for r in reversed(ev_rows)]
    birds = list_birds(store, project, division=division, limit=20)["birds"]
    adv = list_advisories(store, project, division=division, limit=ADVISORY_MAX_SURFACED)
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "divisions": div_views,
        "empty_slots": [d["slug"] for d in div_views if d["empty"]],
        "nogoods": nogoods,
        "birds": birds,
        "advisories": adv["advisories"],
        "advisory_summary": {
            "open_total": adv["open_total"],
            "surfaced_count": adv["surfaced_count"],
            "accepted_for_review_count": adv["accepted_for_review_count"],
            "deferred_count": adv["deferred_count"],
            "boundaries": dict(ADVISORY_BOUNDARIES),
        },
        "events": events,
    }


def list_nogoods(store, project, *, division=None, include_retired=False):
    """Return active (or all) nogood rules for `project`."""
    ensure_schema(store)
    sql = "SELECT * FROM league_nogoods WHERE project=?"
    params = [project]
    if division:
        sql += " AND division IN ('*', ?)"
        params.append(division)
    if not include_retired:
        sql += " AND active=1"
    sql += " ORDER BY brine_hard DESC, division ASC, id ASC"
    return {"project": project, "nogoods": [_nogood_view(r) for r in store.q(sql, params)]}


def _loop_config_view(row, project):
    if not row:
        return {
            "project": project,
            "configured": False,
            "enabled": False,
            "closed_game_mode": False,
            "env_mode": "open_fog",
            "corridor": {},
            "high_leverage_divisions": [],
            "fast_lane_rule": "",
            "side_lane_max_minutes": 15.0,
            "side_lane_patterns": ["micro", "polish", "local_polish"],
            "require_closeout": True,
            "invariants": [],
            "poker_enabled": False,
            "poker_stale_minutes": 45.0,
            "poker_cooldown_minutes": 30.0,
            "ratchet_pct": 1.5,
            "sutton_plateau_runs": 2,
            "sutton_min_gain_pct": 0.1,
            "notify_owner_on_sutton": True,
            "noah_ark_enabled": False,
            "noah_ark_base_minutes": 180.0,
            "noah_ark_valley_minutes": 75.0,
            "noah_ark_eta_floor": 0.50,
            "noah_ark_last_eta_hyp": None,
            "noah_ark_dove_fuel_cap": "15m_or_1x_plank",
            "checkin_minutes": 0.0,
            "telescope_enabled": False,
            "telescope_min_pct": 1.0,
            "telescope_base_pct": 1.5,
            "telescope_max_pct": 3.5,
            "telescope_window_pct": 1.5,
            "telescope_regime": "nominal",
            "telescope_scale": 1.0,
            "telescope_reason": "",
            "telescope_updated_at": "",
            "strict_monotonic_promote": False,
            "require_attest_promote": False,
            "max_err_ceiling": None,
            "sutton_regime_gate": False,
            "private_hold_until": "",
            "zero_hutter_guard": False,
            "host_auto_ingest": False,
            "publish_allow_public": False,
            "publish_hook_cmd": "",
            "publish_hook_pool": "devbox_cpu",
            "publish_hook_cwd": "",
            "signal_only_inbox": False,
            "digest_minutes": 0.0,
            "last_digest_at": "",
            "last_corridor_sig": "",
            "shortlist_scale_advisory": False,
            "tattle_enabled": False,
            "tattle_decision_reversal_enabled": False,
            "tattle_value_info_lo": None,
            "tattle_value_info_hi": None,
            "tattle_value_info_unit": "",
            "tattle_grace_minutes": float(TATTLE_HELPER_DEFAULTS["tattle_grace_minutes"]),
            "tattle_include_stale_accepted": False,
            "tattle_stale_accepted_minutes": float(TATTLE_HELPER_DEFAULTS["tattle_stale_accepted_minutes"]),
            "tattle_cooldown_minutes": float(TATTLE_HELPER_DEFAULTS["tattle_cooldown_minutes"]),
            "tattle_max_active": int(TATTLE_HELPER_DEFAULTS["tattle_max_active"]),
            "tattle_min_confidence": float(TATTLE_HELPER_DEFAULTS["tattle_min_confidence"]),
            "tattle_materiality_floor": float(TATTLE_HELPER_DEFAULTS["tattle_materiality_floor"]),
            "actor": "",
            "updated_at": "",
        }
    cg = bool(row.get("closed_game_mode"))
    em = (row.get("env_mode") or "").strip().lower()
    if em not in ENV_MODES:
        em = "closed" if cg else "open_fog"
    t_base = float(row.get("telescope_base_pct") if row.get("telescope_base_pct") is not None else 1.5)
    t_win = float(row.get("telescope_window_pct") if row.get("telescope_window_pct") is not None else t_base)
    return {
        "project": row["project"],
        "configured": True,
        "enabled": bool(row.get("enabled")),
        "closed_game_mode": cg or (em in ("closed", "high_info")),
        "env_mode": em,
        "corridor": _json_loads(row.get("corridor_json"), {}),
        "high_leverage_divisions": _json_loads(row.get("high_leverage_divisions_json"), []),
        "fast_lane_rule": row.get("fast_lane_rule") or "",
        "side_lane_max_minutes": float(row.get("side_lane_max_minutes") if row.get("side_lane_max_minutes") is not None else 15.0),
        "side_lane_patterns": _json_loads(row.get("side_lane_patterns_json"), ["micro", "polish", "local_polish"]),
        "require_closeout": bool(row.get("require_closeout", 1)),
        "invariants": _json_loads(row.get("invariants_json"), []),
        "poker_enabled": bool(row.get("poker_enabled", 1)),
        "poker_stale_minutes": float(row.get("poker_stale_minutes") if row.get("poker_stale_minutes") is not None else 45.0),
        "poker_cooldown_minutes": float(row.get("poker_cooldown_minutes") if row.get("poker_cooldown_minutes") is not None else 30.0),
        "ratchet_pct": float(row.get("ratchet_pct") if row.get("ratchet_pct") is not None else 1.5),
        "sutton_plateau_runs": int(row.get("sutton_plateau_runs") if row.get("sutton_plateau_runs") is not None else 2),
        "sutton_min_gain_pct": float(row.get("sutton_min_gain_pct") if row.get("sutton_min_gain_pct") is not None else 0.1),
        "notify_owner_on_sutton": bool(row.get("notify_owner_on_sutton", 1)),
        "noah_ark_enabled": bool(row.get("noah_ark_enabled", 1)),
        "noah_ark_base_minutes": float(row.get("noah_ark_base_minutes") if row.get("noah_ark_base_minutes") is not None else 180.0),
        "noah_ark_valley_minutes": float(row.get("noah_ark_valley_minutes") if row.get("noah_ark_valley_minutes") is not None else 75.0),
        "noah_ark_eta_floor": float(row.get("noah_ark_eta_floor") if row.get("noah_ark_eta_floor") is not None else 0.50),
        "noah_ark_last_eta_hyp": (float(row["noah_ark_last_eta_hyp"]) if row.get("noah_ark_last_eta_hyp") is not None else None),
        "noah_ark_dove_fuel_cap": (row.get("noah_ark_dove_fuel_cap") or "15m_or_1x_plank"),
        "checkin_minutes": float(row.get("checkin_minutes") if row.get("checkin_minutes") is not None else 0.0),
        "telescope_enabled": bool(row.get("telescope_enabled", 1)),
        "telescope_min_pct": float(row.get("telescope_min_pct") if row.get("telescope_min_pct") is not None else 1.0),
        "telescope_base_pct": t_base,
        "telescope_max_pct": float(row.get("telescope_max_pct") if row.get("telescope_max_pct") is not None else 3.5),
        "telescope_window_pct": round(t_win, 2),
        "telescope_regime": (row.get("telescope_regime") or "nominal"),
        "telescope_scale": round(t_win / t_base, 4) if t_base > 0 else 1.0,
        "telescope_reason": row.get("telescope_reason") or "",
        "telescope_updated_at": row.get("telescope_updated_at") or "",
        "strict_monotonic_promote": bool(row.get("strict_monotonic_promote")),
        "require_attest_promote": bool(row.get("require_attest_promote")),
        "max_err_ceiling": (float(row["max_err_ceiling"]) if row.get("max_err_ceiling") is not None else None),
        "sutton_regime_gate": bool(row.get("sutton_regime_gate")),
        "private_hold_until": row.get("private_hold_until") or "",
        "zero_hutter_guard": bool(row.get("zero_hutter_guard")),
        "host_auto_ingest": bool(row.get("host_auto_ingest")),
        "publish_allow_public": bool(row.get("publish_allow_public")),
        "publish_hook_cmd": row.get("publish_hook_cmd") or "",
        "publish_hook_pool": (row.get("publish_hook_pool") or "devbox_cpu"),
        "publish_hook_cwd": row.get("publish_hook_cwd") or "",
        "signal_only_inbox": bool(row.get("signal_only_inbox")),
        "digest_minutes": float(row.get("digest_minutes") if row.get("digest_minutes") is not None else 0.0),
        "last_digest_at": row.get("last_digest_at") or "",
        "last_corridor_sig": row.get("last_corridor_sig") or "",
        "shortlist_scale_advisory": bool(row.get("shortlist_scale_advisory")),
        "tattle_enabled": bool(row.get("tattle_enabled")),
        "tattle_decision_reversal_enabled": bool(row.get("tattle_decision_reversal_enabled")),
        "tattle_value_info_lo": (float(row["tattle_value_info_lo"]) if row.get("tattle_value_info_lo") is not None else None),
        "tattle_value_info_hi": (float(row["tattle_value_info_hi"]) if row.get("tattle_value_info_hi") is not None else None),
        "tattle_value_info_unit": (row.get("tattle_value_info_unit") or ""),
        "tattle_grace_minutes": float(row["tattle_grace_minutes"]) if row.get("tattle_grace_minutes") is not None else float(TATTLE_HELPER_DEFAULTS["tattle_grace_minutes"]),
        "tattle_include_stale_accepted": bool(row.get("tattle_include_stale_accepted")),
        "tattle_stale_accepted_minutes": float(row["tattle_stale_accepted_minutes"]) if row.get("tattle_stale_accepted_minutes") is not None else float(TATTLE_HELPER_DEFAULTS["tattle_stale_accepted_minutes"]),
        "tattle_cooldown_minutes": float(row["tattle_cooldown_minutes"]) if row.get("tattle_cooldown_minutes") is not None else float(TATTLE_HELPER_DEFAULTS["tattle_cooldown_minutes"]),
        "tattle_max_active": int(row["tattle_max_active"]) if row.get("tattle_max_active") is not None else int(TATTLE_HELPER_DEFAULTS["tattle_max_active"]),
        "tattle_min_confidence": float(row["tattle_min_confidence"]) if row.get("tattle_min_confidence") is not None else float(TATTLE_HELPER_DEFAULTS["tattle_min_confidence"]),
        "tattle_materiality_floor": float(row["tattle_materiality_floor"]) if row.get("tattle_materiality_floor") is not None else float(TATTLE_HELPER_DEFAULTS["tattle_materiality_floor"]),
        "actor": row.get("actor") or "owner",
        "updated_at": row.get("updated_at") or "",
    }


def is_signal_only(store, project):
    """True when `project` enabled deterministic Signal-Only Inbox mode (persist 100%, push actionable anomalies only)."""
    if not project:
        return False
    cfg = get_loop_config(store, project)
    return bool(cfg.get("configured") and cfg.get("enabled") and cfg.get("signal_only_inbox"))


def has_league(store, project):
    """True when `project` has any league division, active nogood, or closed-game loop config."""
    if not project:
        return False
    ensure_schema(store)
    return bool(
        store.one("SELECT 1 n FROM league_divisions WHERE project=? LIMIT 1", (project,))
        or store.one("SELECT 1 n FROM league_nogoods WHERE project=? AND active=1 LIMIT 1", (project,))
        or store.one("SELECT 1 n FROM league_loop_config WHERE project=? AND enabled=1 LIMIT 1", (project,))
        or store.one("SELECT 1 n FROM league_advisories WHERE project=? AND status='OPEN' LIMIT 1", (project,))
    )


def get_loop_config(store, project):
    """Return closed-game loop enforcement config for `project` (defaults when unconfigured)."""
    ensure_schema(store)
    row = store.one("SELECT * FROM league_loop_config WHERE project=?", (project,))
    return _loop_config_view(row, project)


def set_loop_config(store, project, b, *, actor="owner"):
    """Create or update closed-game loop invariants, high-leverage divisions, and fast-lane policy for `project`."""
    ensure_schema(store)
    ts = now()
    with _LOCK:
        cur = get_loop_config(store, project)
        enabled = bool(b["enabled"]) if "enabled" in b and b["enabled"] is not None else (cur["enabled"] if cur["configured"] else True)
        if "env_mode" in b and b["env_mode"] is not None:
            env_mode = str(b["env_mode"]).strip().lower()
            if env_mode not in ENV_MODES:
                raise ValueError(f"env_mode must be one of {ENV_MODES} (got {b['env_mode']!r})")
            closed_game = env_mode in ("closed", "high_info")
        elif "closed_game_mode" in b and b["closed_game_mode"] is not None:
            closed_game = bool(b["closed_game_mode"])
            env_mode = "closed" if closed_game else "open_fog"
        else:
            env_mode = cur["env_mode"] if cur["configured"] else "closed"
            closed_game = env_mode in ("closed", "high_info")
        corridor = dict(cur.get("corridor") or {})
        if isinstance(b.get("corridor"), dict):
            corridor.update(b["corridor"])
        req_close = bool(b["require_closeout"]) if "require_closeout" in b and b["require_closeout"] is not None else cur["require_closeout"]
        if "high_leverage_divisions" in b and b["high_leverage_divisions"] is not None:
            raw_hl = b["high_leverage_divisions"]
            hl_list = [x.strip() for x in (raw_hl.split(",") if isinstance(raw_hl, str) else raw_hl) if str(x).strip()]
            hl_divs = [_norm_slug(x, "high_leverage_division") for x in dict.fromkeys(hl_list)]
        else:
            hl_divs = list(cur["high_leverage_divisions"])
        fast_rule = (" ".join(str(b["fast_lane_rule"]).split())[:400]
                     if "fast_lane_rule" in b and b["fast_lane_rule"] is not None else cur["fast_lane_rule"])
        side_max = _norm_float(b.get("side_lane_max_minutes"), "side_lane_max_minutes")
        side_max = float(side_max) if side_max is not None else float(cur["side_lane_max_minutes"])
        if side_max < 0 or side_max > 720:
            raise ValueError("side_lane_max_minutes must be 0..720")
        if "side_lane_patterns" in b and b["side_lane_patterns"] is not None:
            raw_sp = b["side_lane_patterns"]
            sp_list = [str(x).strip() for x in (raw_sp.split(",") if isinstance(raw_sp, str) else raw_sp) if str(x).strip()]
            side_pats = list(dict.fromkeys(sp_list))[:20]
        else:
            side_pats = list(cur["side_lane_patterns"])
        invs = [] if b.get("clear_invariants") else list(cur["invariants"])
        if "invariants" in b and b["invariants"] is not None:
            raw_invs = b["invariants"]
            if isinstance(raw_invs, str):
                raw_invs = [raw_invs]
            for item in raw_invs:
                txt = " ".join(str(item).split())[:300]
                if txt and txt not in invs:
                    invs.append(txt)
        for item in (b.get("add_invariants") or []):
            txt = " ".join(str(item).split())[:300]
            if txt and txt not in invs:
                invs.append(txt)
        invs = invs[:20]
        poker_en = bool(b["poker_enabled"]) if "poker_enabled" in b and b["poker_enabled"] is not None else (cur["poker_enabled"] if cur["configured"] else True)
        stale_m = _norm_float(b.get("poker_stale_minutes"), "poker_stale_minutes")
        stale_m = float(stale_m) if stale_m is not None else float(cur["poker_stale_minutes"])
        if not (1.0 <= stale_m <= 1440.0):
            raise ValueError("poker_stale_minutes must be 1..1440")
        cool_m = _norm_float(b.get("poker_cooldown_minutes"), "poker_cooldown_minutes")
        cool_m = float(cool_m) if cool_m is not None else float(cur["poker_cooldown_minutes"])
        if not (1.0 <= cool_m <= 1440.0):
            raise ValueError("poker_cooldown_minutes must be 1..1440")
        ratchet_p = _norm_float(b.get("ratchet_pct"), "ratchet_pct")
        ratchet_p = float(ratchet_p) if ratchet_p is not None else float(cur["ratchet_pct"])
        if not (0.05 <= ratchet_p <= 50.0):
            raise ValueError("ratchet_pct must be 0.05..50")
        sutton_n = int(b["sutton_plateau_runs"]) if "sutton_plateau_runs" in b and b["sutton_plateau_runs"] is not None else int(cur["sutton_plateau_runs"])
        if not (2 <= sutton_n <= 20):
            raise ValueError("sutton_plateau_runs must be 2..20")
        sutton_eps = _norm_float(b.get("sutton_min_gain_pct"), "sutton_min_gain_pct")
        sutton_eps = float(sutton_eps) if sutton_eps is not None else float(cur["sutton_min_gain_pct"])
        if not (0.0 <= sutton_eps <= 20.0):
            raise ValueError("sutton_min_gain_pct must be 0..20")
        ntf_owner = bool(b["notify_owner_on_sutton"]) if "notify_owner_on_sutton" in b and b["notify_owner_on_sutton"] is not None else cur["notify_owner_on_sutton"]
        noah_en = bool(b["noah_ark_enabled"]) if "noah_ark_enabled" in b and b["noah_ark_enabled"] is not None else (cur["noah_ark_enabled"] if cur["configured"] else True)
        noah_base = _norm_float(b.get("noah_ark_base_minutes"), "noah_ark_base_minutes")
        noah_base = float(noah_base) if noah_base is not None else float(cur["noah_ark_base_minutes"])
        if not (15.0 <= noah_base <= 1440.0):
            raise ValueError("noah_ark_base_minutes must be 15..1440")
        noah_val = _norm_float(b.get("noah_ark_valley_minutes"), "noah_ark_valley_minutes")
        noah_val = float(noah_val) if noah_val is not None else float(cur["noah_ark_valley_minutes"])
        if not (15.0 <= noah_val <= 1440.0):
            raise ValueError("noah_ark_valley_minutes must be 15..1440")
        noah_eta_fl = _norm_float(b.get("noah_ark_eta_floor"), "noah_ark_eta_floor")
        noah_eta_fl = float(noah_eta_fl) if noah_eta_fl is not None else float(cur["noah_ark_eta_floor"])
        if not (0.0 <= noah_eta_fl <= 1.0):
            raise ValueError("noah_ark_eta_floor must be 0..1")
        noah_eta = _norm_float(
            b["noah_ark_last_eta_hyp"] if "noah_ark_last_eta_hyp" in b else b.get("eta_hyp"),
            "eta_hyp",
        ) if ("noah_ark_last_eta_hyp" in b or "eta_hyp" in b) else cur["noah_ark_last_eta_hyp"]
        dove_cap = (" ".join(str(b["noah_ark_dove_fuel_cap"]).split())[:120]
                    if "noah_ark_dove_fuel_cap" in b and b["noah_ark_dove_fuel_cap"] is not None
                    else cur["noah_ark_dove_fuel_cap"]) or "15m_or_1x_plank"
        checkin_m = _norm_float(b.get("checkin_minutes"), "checkin_minutes")
        checkin_m = float(checkin_m) if checkin_m is not None else float(cur["checkin_minutes"])
        if checkin_m != 0.0 and not (5.0 <= checkin_m <= 1440.0):
            raise ValueError("checkin_minutes must be 0 (off) or 5..1440")
        tel_en = bool(b["telescope_enabled"]) if "telescope_enabled" in b and b["telescope_enabled"] is not None else (cur["telescope_enabled"] if cur["configured"] else True)
        tel_min = _norm_float(b.get("telescope_min_pct"), "telescope_min_pct")
        tel_min = float(tel_min) if tel_min is not None else float(cur["telescope_min_pct"])
        tel_base = _norm_float(b.get("telescope_base_pct"), "telescope_base_pct")
        tel_base = float(tel_base) if tel_base is not None else float(cur["telescope_base_pct"])
        tel_max = _norm_float(b.get("telescope_max_pct"), "telescope_max_pct")
        tel_max = float(tel_max) if tel_max is not None else float(cur["telescope_max_pct"])
        if not (0.1 <= tel_min <= tel_base <= tel_max <= 25.0):
            raise ValueError(f"telescope bounds must satisfy 0.1 <= min <= base <= max <= 25 (got {tel_min}/{tel_base}/{tel_max})")
        tel_win = _norm_float(b.get("telescope_window_pct"), "telescope_window_pct")
        tel_win = float(tel_win) if tel_win is not None else float(cur["telescope_window_pct"] if cur["configured"] else tel_base)
        tel_win = round(max(tel_min, min(tel_max, tel_win)), 2)
        tel_reg = cur.get("telescope_regime") or "nominal"
        tel_rsn = cur.get("telescope_reason") or ""
        tel_uat = cur.get("telescope_updated_at") or ""
        strict_mono = bool(b["strict_monotonic_promote"]) if "strict_monotonic_promote" in b and b["strict_monotonic_promote"] is not None else cur["strict_monotonic_promote"]
        req_att = bool(b["require_attest_promote"]) if "require_attest_promote" in b and b["require_attest_promote"] is not None else cur["require_attest_promote"]
        if "max_err_ceiling" in b:
            raw_me = b["max_err_ceiling"]
            if raw_me in (None, "", "off", "none"):
                max_err_c = None
            else:
                max_err_c = _norm_float(raw_me, "max_err_ceiling")
                if max_err_c is not None and max_err_c < 0.0:
                    raise ValueError("max_err_ceiling must be >= 0")
        else:
            max_err_c = cur["max_err_ceiling"]
        sutton_gate = bool(b["sutton_regime_gate"]) if "sutton_regime_gate" in b and b["sutton_regime_gate"] is not None else cur["sutton_regime_gate"]
        if "private_hold_until" in b and b["private_hold_until"] is not None:
            raw_ph = str(b["private_hold_until"]).strip()
            if raw_ph.lower() in ("", "off", "none", "clear"):
                priv_hold = ""
            else:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_ph):
                    raise ValueError(f"private_hold_until must be YYYY-MM-DD or 'off' (got {raw_ph!r})")
                priv_hold = raw_ph
        else:
            priv_hold = cur["private_hold_until"]
        zero_hut = bool(b["zero_hutter_guard"]) if "zero_hutter_guard" in b and b["zero_hutter_guard"] is not None else cur["zero_hutter_guard"]
        auto_ing = bool(b["host_auto_ingest"]) if "host_auto_ingest" in b and b["host_auto_ingest"] is not None else cur["host_auto_ingest"]
        pub_allow = bool(b["publish_allow_public"]) if "publish_allow_public" in b and b["publish_allow_public"] is not None else cur["publish_allow_public"]
        pub_hook = (str(b["publish_hook_cmd"]).strip()[:400]
                    if "publish_hook_cmd" in b and b["publish_hook_cmd"] is not None else cur["publish_hook_cmd"])
        if pub_hook.lower() in ("off", "none", "clear"):
            pub_hook = ""
        pub_pool = (str(b["publish_hook_pool"]).strip()[:40]
                    if "publish_hook_pool" in b and b["publish_hook_pool"] is not None else cur["publish_hook_pool"]) or "devbox_cpu"
        pub_cwd = (str(b["publish_hook_cwd"]).strip()[:300]
                   if "publish_hook_cwd" in b and b["publish_hook_cwd"] is not None else cur["publish_hook_cwd"])
        if pub_cwd.lower() in ("off", "none", "clear"):
            pub_cwd = ""
        sig_only = bool(b["signal_only_inbox"]) if "signal_only_inbox" in b and b["signal_only_inbox"] is not None else cur["signal_only_inbox"]
        dig_m = _norm_float(b.get("digest_minutes"), "digest_minutes")
        dig_m = float(dig_m) if dig_m is not None else float(cur["digest_minutes"])
        if dig_m != 0.0 and not (5.0 <= dig_m <= 1440.0):
            raise ValueError("digest_minutes must be 0 (off) or 5..1440")
        last_dig = cur.get("last_digest_at") or ""
        last_csig = cur.get("last_corridor_sig") or ""
        shortlist_adv = (
            bool(b["shortlist_scale_advisory"])
            if "shortlist_scale_advisory" in b and b["shortlist_scale_advisory"] is not None
            else cur["shortlist_scale_advisory"]
        )
        tattle_en = (
            bool(b["tattle_enabled"])
            if "tattle_enabled" in b and b["tattle_enabled"] is not None
            else cur["tattle_enabled"]
        )
        tattle_dr_en = (
            bool(b["tattle_decision_reversal_enabled"])
            if "tattle_decision_reversal_enabled" in b and b["tattle_decision_reversal_enabled"] is not None
            else cur["tattle_decision_reversal_enabled"]
        )
        tattle_val_lo = cur.get("tattle_value_info_lo")
        if "tattle_value_info_lo" in b:
            raw_vlo = b.get("tattle_value_info_lo")
            tattle_val_lo = None if raw_vlo in (None, "", "none", "off") else _norm_float(raw_vlo, "tattle_value_info_lo")
        tattle_val_hi = cur.get("tattle_value_info_hi")
        if "tattle_value_info_hi" in b:
            raw_vhi = b.get("tattle_value_info_hi")
            tattle_val_hi = None if raw_vhi in (None, "", "none", "off") else _norm_float(raw_vhi, "tattle_value_info_hi")
        if tattle_val_lo is not None and tattle_val_lo < 0.0:
            raise ValueError("tattle_value_info_lo must be >= 0")
        if tattle_val_hi is not None and tattle_val_hi <= 0.0:
            raise ValueError("tattle_value_info_hi must be > 0")
        if tattle_val_lo is not None and tattle_val_hi is not None and not (tattle_val_lo < tattle_val_hi):
            raise ValueError("tattle_value_info_lo must be strictly less than tattle_value_info_hi")
        tattle_val_unit = (
            " ".join(str(b["tattle_value_info_unit"]).split()).strip()[:40]
            if "tattle_value_info_unit" in b and b["tattle_value_info_unit"] is not None
            else (cur.get("tattle_value_info_unit") or "")
        )
        if tattle_val_unit.lower() in ("none", "off", "clear"):
            tattle_val_unit = ""
        tattle_grace = _norm_float(b.get("tattle_grace_minutes"), "tattle_grace_minutes")
        tattle_grace = float(tattle_grace) if tattle_grace is not None else float(cur["tattle_grace_minutes"])
        if not (5.0 <= tattle_grace <= 2880.0):
            raise ValueError("tattle_grace_minutes must be 5..2880")
        tattle_inc_sa = (
            bool(b["tattle_include_stale_accepted"])
            if "tattle_include_stale_accepted" in b and b["tattle_include_stale_accepted"] is not None
            else cur["tattle_include_stale_accepted"]
        )
        tattle_stale_acc = _norm_float(b.get("tattle_stale_accepted_minutes"), "tattle_stale_accepted_minutes")
        tattle_stale_acc = float(tattle_stale_acc) if tattle_stale_acc is not None else float(cur["tattle_stale_accepted_minutes"])
        if not (15.0 <= tattle_stale_acc <= 4320.0):
            raise ValueError("tattle_stale_accepted_minutes must be 15..4320")
        tattle_cool = _norm_float(b.get("tattle_cooldown_minutes"), "tattle_cooldown_minutes")
        tattle_cool = float(tattle_cool) if tattle_cool is not None else float(cur["tattle_cooldown_minutes"])
        if not (15.0 <= tattle_cool <= 4320.0):
            raise ValueError("tattle_cooldown_minutes must be 15..4320")
        tattle_max = (
            int(b["tattle_max_active"])
            if "tattle_max_active" in b and b["tattle_max_active"] is not None
            else int(cur["tattle_max_active"])
        )
        if not (1 <= tattle_max <= 5):
            raise ValueError("tattle_max_active must be 1..5")
        tattle_min_c = _norm_float(b.get("tattle_min_confidence"), "tattle_min_confidence")
        tattle_min_c = float(tattle_min_c) if tattle_min_c is not None else float(cur["tattle_min_confidence"])
        if not (0.5 <= tattle_min_c <= 1.0):
            raise ValueError("tattle_min_confidence must be 0.5..1.0")
        tattle_mat_fl = _norm_float(b.get("tattle_materiality_floor"), "tattle_materiality_floor")
        tattle_mat_fl = float(tattle_mat_fl) if tattle_mat_fl is not None else float(cur["tattle_materiality_floor"])
        if not (0.0 < tattle_mat_fl <= 1e12):
            raise ValueError("tattle_materiality_floor must be > 0")
        store.x(
            "INSERT INTO league_loop_config(project,enabled,closed_game_mode,env_mode,corridor_json,"
            "high_leverage_divisions_json,fast_lane_rule,side_lane_max_minutes,side_lane_patterns_json,"
            "require_closeout,invariants_json,poker_enabled,poker_stale_minutes,poker_cooldown_minutes,"
            "ratchet_pct,sutton_plateau_runs,sutton_min_gain_pct,notify_owner_on_sutton,"
            "noah_ark_enabled,noah_ark_base_minutes,noah_ark_valley_minutes,noah_ark_eta_floor,"
            "noah_ark_last_eta_hyp,noah_ark_dove_fuel_cap,checkin_minutes,"
            "telescope_enabled,telescope_min_pct,telescope_base_pct,telescope_max_pct,"
            "telescope_window_pct,telescope_regime,telescope_reason,telescope_updated_at,"
            "strict_monotonic_promote,require_attest_promote,max_err_ceiling,sutton_regime_gate,"
            "private_hold_until,zero_hutter_guard,host_auto_ingest,"
            "publish_allow_public,publish_hook_cmd,publish_hook_pool,publish_hook_cwd,"
            "signal_only_inbox,digest_minutes,last_digest_at,last_corridor_sig,shortlist_scale_advisory,"
            "tattle_enabled,tattle_decision_reversal_enabled,tattle_value_info_lo,tattle_value_info_hi,tattle_value_info_unit,"
            "tattle_grace_minutes,tattle_include_stale_accepted,tattle_stale_accepted_minutes,"
            "tattle_cooldown_minutes,tattle_max_active,tattle_min_confidence,tattle_materiality_floor,actor,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(project) DO UPDATE SET enabled=excluded.enabled, closed_game_mode=excluded.closed_game_mode, "
            "env_mode=excluded.env_mode, corridor_json=excluded.corridor_json, "
            "high_leverage_divisions_json=excluded.high_leverage_divisions_json, fast_lane_rule=excluded.fast_lane_rule, "
            "side_lane_max_minutes=excluded.side_lane_max_minutes, side_lane_patterns_json=excluded.side_lane_patterns_json, "
            "require_closeout=excluded.require_closeout, invariants_json=excluded.invariants_json, "
            "poker_enabled=excluded.poker_enabled, poker_stale_minutes=excluded.poker_stale_minutes, "
            "poker_cooldown_minutes=excluded.poker_cooldown_minutes, ratchet_pct=excluded.ratchet_pct, "
            "sutton_plateau_runs=excluded.sutton_plateau_runs, sutton_min_gain_pct=excluded.sutton_min_gain_pct, "
            "notify_owner_on_sutton=excluded.notify_owner_on_sutton, noah_ark_enabled=excluded.noah_ark_enabled, "
            "noah_ark_base_minutes=excluded.noah_ark_base_minutes, noah_ark_valley_minutes=excluded.noah_ark_valley_minutes, "
            "noah_ark_eta_floor=excluded.noah_ark_eta_floor, noah_ark_last_eta_hyp=excluded.noah_ark_last_eta_hyp, "
            "noah_ark_dove_fuel_cap=excluded.noah_ark_dove_fuel_cap, checkin_minutes=excluded.checkin_minutes, "
            "telescope_enabled=excluded.telescope_enabled, telescope_min_pct=excluded.telescope_min_pct, "
            "telescope_base_pct=excluded.telescope_base_pct, telescope_max_pct=excluded.telescope_max_pct, "
            "telescope_window_pct=excluded.telescope_window_pct, telescope_regime=excluded.telescope_regime, "
            "telescope_reason=excluded.telescope_reason, telescope_updated_at=excluded.telescope_updated_at, "
            "strict_monotonic_promote=excluded.strict_monotonic_promote, "
            "require_attest_promote=excluded.require_attest_promote, max_err_ceiling=excluded.max_err_ceiling, "
            "sutton_regime_gate=excluded.sutton_regime_gate, private_hold_until=excluded.private_hold_until, "
            "zero_hutter_guard=excluded.zero_hutter_guard, host_auto_ingest=excluded.host_auto_ingest, "
            "publish_allow_public=excluded.publish_allow_public, publish_hook_cmd=excluded.publish_hook_cmd, "
            "publish_hook_pool=excluded.publish_hook_pool, publish_hook_cwd=excluded.publish_hook_cwd, "
            "signal_only_inbox=excluded.signal_only_inbox, digest_minutes=excluded.digest_minutes, "
            "shortlist_scale_advisory=excluded.shortlist_scale_advisory, "
            "tattle_enabled=excluded.tattle_enabled, tattle_decision_reversal_enabled=excluded.tattle_decision_reversal_enabled, "
            "tattle_value_info_lo=excluded.tattle_value_info_lo, tattle_value_info_hi=excluded.tattle_value_info_hi, "
            "tattle_value_info_unit=excluded.tattle_value_info_unit, tattle_grace_minutes=excluded.tattle_grace_minutes, "
            "tattle_include_stale_accepted=excluded.tattle_include_stale_accepted, "
            "tattle_stale_accepted_minutes=excluded.tattle_stale_accepted_minutes, "
            "tattle_cooldown_minutes=excluded.tattle_cooldown_minutes, tattle_max_active=excluded.tattle_max_active, "
            "tattle_min_confidence=excluded.tattle_min_confidence, tattle_materiality_floor=excluded.tattle_materiality_floor, "
            "actor=excluded.actor, updated_at=excluded.updated_at",
            (project, int(enabled), int(closed_game), env_mode, json.dumps(corridor, sort_keys=True),
             json.dumps(hl_divs), fast_rule, side_max, json.dumps(side_pats), int(req_close), json.dumps(invs),
             int(poker_en), stale_m, cool_m, ratchet_p, sutton_n, sutton_eps, int(ntf_owner),
             int(noah_en), noah_base, noah_val, noah_eta_fl, noah_eta, dove_cap, checkin_m,
             int(tel_en), tel_min, tel_base, tel_max, tel_win, tel_reg, tel_rsn, tel_uat,
             int(strict_mono), int(req_att), max_err_c, int(sutton_gate), priv_hold, int(zero_hut), int(auto_ing),
             int(pub_allow), pub_hook, pub_pool, pub_cwd, int(sig_only), dig_m, last_dig, last_csig, int(shortlist_adv),
             int(tattle_en), int(tattle_dr_en), tattle_val_lo, tattle_val_hi, tattle_val_unit,
             tattle_grace, int(tattle_inc_sa), tattle_stale_acc, tattle_cool, tattle_max,
             tattle_min_c, tattle_mat_fl, actor, ts),
        )
        _log_event(store, project, "*", "", "loop_config_set", actor=actor,
                   detail={"enabled": enabled, "env_mode": env_mode, "poker_enabled": poker_en,
                           "noah_ark_enabled": noah_en, "checkin_minutes": checkin_m, "eta_hyp": noah_eta,
                           "telescope_enabled": tel_en, "telescope_bounds": [tel_min, tel_base, tel_max],
                           "strict_monotonic_promote": strict_mono, "require_attest_promote": req_att,
                           "max_err_ceiling": max_err_c, "sutton_regime_gate": sutton_gate,
                           "private_hold_until": priv_hold, "zero_hutter_guard": zero_hut,
                           "host_auto_ingest": auto_ing,
                           "high_leverage_divisions": hl_divs, "ratchet_pct": ratchet_p,
                           "sutton_plateau_runs": sutton_n, "invariants": len(invs)})
        row = store.one("SELECT * FROM league_loop_config WHERE project=?", (project,))
    return _loop_config_view(row, project)


_HL_AUTO_RX = re.compile(r"(?:vast|blast|closed_game|rho|pocket|trophy|prize)", re.I)
_SIDE_ALLOW_RX = re.compile(r"(?:smoke|pocket|rho|probe|flea|bird|verify|in100|in25|dict|wrt|blast|vast|sync|dump|export)", re.I)


def _active_high_leverage_divisions(store, project, cfg=None):
    cfg = cfg or get_loop_config(store, project)
    divs = store.q("SELECT * FROM league_divisions WHERE project=? ORDER BY slug ASC", (project,))
    explicit = set(cfg.get("high_leverage_divisions") or ())
    out = []
    for d in divs:
        slug = d["slug"]
        is_hl = (slug in explicit) or bool(_HL_AUTO_RX.search(slug))
        if not is_hl:
            continue
        has_t = bool(store.one(
            "SELECT 1 n FROM league_entries WHERE project=? AND division=? AND belnap='T' LIMIT 1",
            (project, slug),
        ))
        out.append({"slug": slug, "kind": d["kind"], "empty": not has_t, "gate_spec": d.get("gate_spec") or ""})
    for slug in sorted(explicit):
        if not any(x["slug"] == slug for x in out):
            out.append({"slug": slug, "kind": "bracket", "empty": True, "gate_spec": ""})
    return out


def check_leverage_guard(store, project, *, name="", argv=None, pool="", host="", hours=None, gpu_mib=None, division=None):
    """High-leverage vs side-lane guard for `sb chain add` and `sb run`.

    Permits fast smokes (<= side_lane_max_minutes, default 15m), Vast/high-leverage runs, and side local pocket
    probes with zero friction. Flags/warns when a long (>15m) local micro-polish job risks starving or delaying
    an active Vast/high-leverage closed-game division.
    """
    if not project or not has_league(store, project):
        return {"flagged": False, "code": None, "warning": None, "high_leverage_open": []}
    cfg = get_loop_config(store, project)
    if cfg["configured"] and not cfg["enabled"]:
        return {"flagged": False, "code": None, "warning": None, "high_leverage_open": []}
    hl_divs = _active_high_leverage_divisions(store, project, cfg)
    open_hl = [d for d in hl_divs if d["empty"]]
    if not open_hl and not (cfg["configured"] and cfg.get("fast_lane_rule")):
        return {"flagged": False, "code": None, "warning": None, "high_leverage_open": []}

    p_low = (pool or "").lower()
    h_low = (host or "").lower()
    n_low = (name or "").lower()
    if "vast" in p_low or "vast" in h_low or re.search(r"(?:^|[^a-z0-9])vast(?:[^a-z0-9]|$)|vast_", n_low):
        return {"flagged": False, "code": None, "warning": None, "high_leverage_open": [d["slug"] for d in open_hl]}
    hl_slugs = {d["slug"] for d in hl_divs}
    if division and division in hl_slugs:
        return {"flagged": False, "code": None, "warning": None, "high_leverage_open": [d["slug"] for d in open_hl]}

    max_min = float(cfg.get("side_lane_max_minutes") or 15.0)
    dur_min = (float(hours) * 60.0) if hours is not None else None
    if dur_min is not None and dur_min <= max_min:
        return {"flagged": False, "code": None, "warning": None, "high_leverage_open": [d["slug"] for d in open_hl]}

    haystack = " ".join([str(name or "")] + [str(a) for a in (argv or [])])
    pats = cfg.get("side_lane_patterns") or ["micro", "polish", "local_polish"]
    matched_pat = None
    for pat in pats:
        if not pat:
            continue
        try:
            if re.search(pat, haystack, re.I):
                matched_pat = pat
                break
        except re.error:
            if pat.lower() in haystack.lower():
                matched_pat = pat
                break
    is_side_pocket_or_smoke = bool(_SIDE_ALLOW_RX.search(haystack))
    long_local_gpu = bool(gpu_mib and dur_min is not None and dur_min > max_min and not is_side_pocket_or_smoke and open_hl)

    if not matched_pat and not long_local_gpu:
        return {"flagged": False, "code": None, "warning": None, "high_leverage_open": [d["slug"] for d in open_hl]}

    open_names = ", ".join(d["slug"] for d in (open_hl or hl_divs)[:4])
    why = (f"matches local micro-polish pattern {matched_pat!r}" if matched_pat
           else f"long local GPU run ({int(round(dur_min or 0))}m > {int(round(max_min))}m side-lane cap)")
    rule_s = f" Fast-lane rule: {cfg['fast_lane_rule']}" if cfg.get("fast_lane_rule") else ""
    warn = (
        f"HIGH_LEVERAGE_STARVATION_WARN: {name or 'job'} ({why}) while open high-leverage division(s) "
        f"[{open_names}] await receipts. Keep local side runs <= {int(round(max_min))}m smokes or tagged side pockets, "
        f"and keep Vast/high-leverage lanes fed.{rule_s}"
    )
    return {
        "flagged": True,
        "code": "HIGH_LEVERAGE_STARVATION_WARN",
        "warning": warn,
        "matched_pattern": matched_pat,
        "duration_min": dur_min,
        "side_lane_max_minutes": max_min,
        "high_leverage_open": [d["slug"] for d in open_hl],
    }


def is_job_logged(store, project, job_id):
    """True when `job_id` is recorded in league_entries, league_nogoods, league_events, or league_job_closeouts."""
    if not job_id:
        return True
    ensure_schema(store)
    if store.one("SELECT 1 n FROM league_job_closeouts WHERE job_id=?", (job_id,)):
        return True
    if store.one("SELECT 1 n FROM league_entries WHERE project=? AND job_id=? LIMIT 1", (project, job_id)):
        return True
    if store.one("SELECT 1 n FROM league_nogoods WHERE project=? AND evidence LIKE ? LIMIT 1", (project, f"%{job_id}%")):
        return True
    if store.one("SELECT 1 n FROM league_events WHERE project=? AND detail_json LIKE ? LIMIT 1", (project, f"%{job_id}%")):
        return True
    return False


def closeout_job(store, project, job_id, *, status="skipped", note="", actor="owner"):
    """Explicitly mark a completed/failed job as closed out in `sb league` (e.g. housekeeping or already logged)."""
    ensure_schema(store)
    jid = (job_id or "").strip()
    if not jid:
        raise ValueError("job_id is required")
    st = (status or "skipped").strip().lower()
    if st not in ("logged", "skipped"):
        raise ValueError("status must be 'logged' or 'skipped'")
    ts = now()
    with _LOCK:
        store.x(
            "INSERT INTO league_job_closeouts(job_id,project,status,note,actor,closed_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(job_id) DO UPDATE SET status=excluded.status, note=excluded.note, "
            "actor=excluded.actor, closed_at=excluded.closed_at",
            (jid, project, st, (note or "").strip()[:300], actor, ts),
        )
        _log_event(store, project, "*", "", "job_closeout", to_state=st.upper(), actor=actor,
                   detail={"job_id": jid, "status": st, "note": note})
        row = store.one("SELECT * FROM league_job_closeouts WHERE job_id=?", (jid,))
    return dict(row)


def pending_closeouts(store, project, *, hours=48, limit=25):
    """Return recent finished/failed Switchboard jobs on `project` with no receipt/nogood/closeout in `sb league`."""
    ensure_schema(store)
    if not project or not has_league(store, project):
        return {"project": project, "hours": hours, "pending": [], "count": 0}
    import time as _time
    from .store import iso_from_epoch
    since = iso_from_epoch(_time.time() - max(1.0, float(hours)) * 3600.0)
    rows = store.q(
        "SELECT id, name, state, exit_code, host, finished_at, reason FROM jobs "
        "WHERE project=? AND state IN ('done','finished','failed','timeout') "
        "AND COALESCE(agent, '') != 'sb-local-checks' "
        "AND COALESCE(finished_at, created_at) >= ? ORDER BY COALESCE(finished_at, created_at) DESC LIMIT ?",
        (project, since, max(1, min(int(limit) * 4, 400))),
    )
    out = []
    for r in rows:
        jid = r["id"]
        if is_job_logged(store, project, jid):
            continue
        ok_exit = (r["state"] in ("done", "finished") and (r["exit_code"] in (0, None)))
        suggested = (
            f"sb league add <division> {r['name']} --state T --job {jid} --dispatch-bird"
            if ok_exit else
            f"sb league nogood add <division> \"<why {r['name']} failed>\" --evidence {jid}"
        )
        out.append({
            "job_id": jid,
            "name": r["name"],
            "state": r["state"],
            "exit_code": r["exit_code"],
            "host": r.get("host") or "",
            "finished_at": r.get("finished_at") or "",
            "reason": r.get("reason") or "",
            "suggested_cmd": suggested,
        })
        if len(out) >= limit:
            break
    return {"project": project, "hours": hours, "pending": out, "count": len(out)}


def closeout_nudge_line(store, project, job_id, task_name, *, failed=False):
    """One-line deterministic closeout nudge for `[CHAIN DONE]` / `[CHAIN FAILED]`, or '' when project has no league."""
    if not project or not has_league(store, project):
        return ""
    cfg = get_loop_config(store, project)
    if cfg["configured"] and (not cfg["enabled"] or not cfg["require_closeout"]):
        return ""
    if is_job_logged(store, project, job_id):
        return ""
    pend_n = pending_closeouts(store, project, hours=48, limit=25)["count"]
    if failed:
        return (f" [LEAGUE CLOSEOUT: log failure {job_id} via `sb league nogood add <division> \"<reason>\" --evidence {job_id}` "
                f"or `sb league closeout {job_id} --status skipped`; pending_unlogged={pend_n}]")
    return (f" [LEAGUE CLOSEOUT: log {job_id} via `sb league add <division> {task_name} --state T --job {job_id} [--dispatch-bird]` "
            f"or `sb league closeout {job_id} --status skipped`; pending_unlogged={pend_n}]")


def _poke_view(row):
    if not row:
        return None
    return {
        "id": row["id"],
        "project": row["project"],
        "division": row["division"],
        "kind": row["kind"],
        "poke_key": row["poke_key"],
        "severity": row["severity"],
        "summary": row["summary"],
        "detail": _json_loads(row.get("detail_json"), {}),
        "notify_owner": bool(row.get("notify_owner")),
        "target_agent": row.get("target_agent") or "",
        "created_at": row["created_at"],
        "delivered_at": row.get("delivered_at") or "",
        "acked_at": row.get("acked_at") or "",
        "acked_by": row.get("acked_by") or "",
        "ack_note": row.get("ack_note") or "",
    }


def _enqueue_poke(store, project, *, division="*", kind, poke_key, summary, severity="info",
                  detail=None, notify_owner=False, cooldown_minutes=None, dry_run=False):
    """Idempotently record a deterministic Host Poker event for delivery to the project lead (and optionally owner)."""
    ensure_schema(store)
    if cooldown_minutes is not None:
        last = store.one(
            "SELECT * FROM league_pokes WHERE project=? AND poke_key=? ORDER BY created_at DESC LIMIT 1",
            (project, poke_key),
        )
        if last and (time.time() - epoch(last["created_at"])) < float(cooldown_minutes) * 60.0:
            return None
    else:
        existing = store.one(
            "SELECT * FROM league_pokes WHERE project=? AND poke_key=? LIMIT 1",
            (project, poke_key),
        )
        if existing:
            return None
    pid = f"pk-{secrets.token_hex(4)}"
    ts = now()
    rec = {
        "id": pid, "project": project, "division": division or "*", "kind": kind,
        "poke_key": poke_key, "severity": severity, "summary": summary[:1000],
        "detail": detail or {}, "notify_owner": bool(notify_owner),
        "target_agent": "", "created_at": ts, "delivered_at": "",
        "acked_at": "", "acked_by": "", "ack_note": "",
    }
    if dry_run:
        return rec
    store.x(
        "INSERT INTO league_pokes(id,project,division,kind,poke_key,severity,summary,detail_json,"
        "notify_owner,target_agent,created_at,delivered_at,acked_at,acked_by,ack_note) "
        "VALUES(?,?,?,?,?,?,?,?,?,'',?,'','','','')",
        (pid, project, division or "*", kind, poke_key, severity, summary[:1000],
         json.dumps(detail or {}, sort_keys=True), int(bool(notify_owner)), ts),
    )
    _log_event(store, project, division or "*", "", f"poker_{kind.lower()}", to_state=pid,
               actor="host-poker", detail={"poke_id": pid, "kind": kind, "notify_owner": bool(notify_owner)})
    return _poke_view(store.one("SELECT * FROM league_pokes WHERE id=?", (pid,)))


def _maybe_poke_seam_plank(store, project, division, bird_id, cast_plank, nogood):
    """Queue a deterministic SEAM_PLANK_CLIFF poke when a plank-scale Flea casts a SeamPlank cliff."""
    cfg = get_loop_config(store, project)
    if not (cfg["configured"] and cfg["enabled"] and cfg["poker_enabled"]):
        return None
    ng_id = (nogood or {}).get("id") or "-"
    good_b = cast_plank.get("good_branch") or cast_plank.get("from_branch") or ""
    cliff_b = cast_plank.get("cliff_branch") or ""
    summary = (
        f"[LEAGUE HOST POKE: SEAM_PLANK_CLIFF] {division}: {bird_id}/{cast_plank['plank_id']} hit cliff "
        f"{cliff_b} from {good_b} (contestable Brine {ng_id}). "
        f"Route next Flea/Ant around cliff or pivot to next rho(x) pocket."
    )
    return _enqueue_poke(
        store, project, division=division, kind="SEAM_PLANK_CLIFF",
        poke_key=f"seamplank:{bird_id}:{cast_plank['plank_id']}",
        summary=summary, severity="action",
        detail={"bird_id": bird_id, "plank_id": cast_plank["plank_id"],
                "good_branch": good_b, "cliff_branch": cliff_b,
                "nogood_id": ng_id},
    )


def _record_poker_observation(store, project, div_row, entry_row, *, prev_ref_val=None, is_rejection=False, eta_hyp=None, actor="owner"):
    """Update per-division rolling ratchet & Sutton/Monkey-Bound plateau state; enqueue pokes when thresholds cross."""
    if not div_row or not entry_row:
        return None
    val = entry_row.get("primary_value")
    belnap = entry_row.get("belnap") or "U"
    # Bare [U] registration without measurement yet is neither a gain nor a plateau.
    if not is_rejection and belnap != "F" and val is None:
        return None

    cfg = get_loop_config(store, project)
    poker_active = bool(cfg["configured"] and cfg["enabled"] and cfg["poker_enabled"])
    ratchet_pct = (float(cfg.get("telescope_window_pct") or 1.5)
                   if (cfg["configured"] and cfg.get("telescope_enabled", True) and cfg.get("env_mode") in ("closed", "high_info"))
                   else float(cfg.get("ratchet_pct") or 1.5))
    sutton_runs = int(cfg.get("sutton_plateau_runs") or 2)
    sutton_eps = float(cfg.get("sutton_min_gain_pct") if cfg.get("sutton_min_gain_pct") is not None else 0.1)
    direction = div_row.get("direction") or "min"
    div_slug = div_row["slug"]

    meta = _json_loads(div_row.get("metadata_json"), {})
    # Auto-track eta_hyp telemetry from entry arg or secondary metadata into Noah's Ark titration config
    sec_obs = _json_loads(entry_row.get("secondary_json"), {})
    eta_val = eta_hyp if eta_hyp is not None else sec_obs.get("eta_hyp")
    if cfg["configured"] and eta_val is not None:
        try:
            store.x("UPDATE league_loop_config SET noah_ark_last_eta_hyp=? WHERE project=?",
                    (float(eta_val), project))
        except (TypeError, ValueError):
            pass
    pm = dict(meta.get("poker") or {})
    anchor = pm.get("ratchet_anchor")
    anchor_just_set = False
    if anchor is None and prev_ref_val is not None:
        anchor = float(prev_ref_val)
    elif anchor is None and val is not None and not is_rejection and belnap == "T":
        anchor = float(val)
        pm["ratchet_anchor"] = anchor
        pm["ratchet_anchor_entry"] = entry_row["id"]
        anchor_just_set = True

    ref_val = float(prev_ref_val) if prev_ref_val is not None else (
        None if anchor_just_set else (float(anchor) if anchor is not None else None)
    )
    gain_pct = None
    if val is not None and ref_val not in (None, 0.0):
        raw_g = (ref_val - float(val)) if direction == "min" else (float(val) - ref_val)
        gain_pct = (raw_g / abs(ref_val)) * 100.0
    ratchet_gain_pct = None
    if val is not None and anchor not in (None, 0.0) and not anchor_just_set:
        raw_rg = (float(anchor) - float(val)) if direction == "min" else (float(val) - float(anchor))
        ratchet_gain_pct = (raw_rg / abs(float(anchor))) * 100.0

    # Check if this observation flattens below corridor L (when env_mode in {closed, high_info})
    below_L = False
    corridor_L = None
    if cfg.get("env_mode") in ("closed", "high_info"):
        corr = cfg.get("corridor") or {}
        c_div = (corr.get("division") or "").strip()
        if corr.get("L") is not None and (not c_div or c_div == div_slug) and val is not None:
            corridor_L = float(corr["L"])
            c_dir = corr.get("direction") or direction
            below_L = (float(val) > corridor_L) if c_dir == "min" else (float(val) < corridor_L)

    ts = now()
    poked = None

    # 1. Rolling -1.5% (or +1.5% for max) ratchet crossing
    if not is_rejection and belnap != "F" and ratchet_gain_pct is not None and ratchet_gain_pct >= ratchet_pct:
        old_anchor = float(anchor)
        pm["ratchet_anchor"] = float(val)
        pm["ratchet_anchor_entry"] = entry_row["id"]
        pm["plateau_streak"] = 0
        pm["plateau_entries"] = []
        pm["last_sutton_streak_escalated"] = 0
        pm["sutton_locked_regime"] = ""
        pm["sutton_locked_at"] = ""
        pm["last_gain_at"] = ts
        if poker_active:
            sign = "-" if direction == "min" else "+"
            summary = (
                f"[LEAGUE HOST POKE: RATCHET_CROSS] {div_slug}: {entry_row['name']} ({entry_row['id']}) crossed "
                f"rolling {sign}{ratchet_pct:g}% ratchet ({sign}{ratchet_gain_pct:.2f}% vs anchor {old_anchor:g} -> "
                f"{float(val):g}). Lock [T], fire --dispatch-bird expansion, and launch next high-leverage target."
            )
            poked = _enqueue_poke(
                store, project, division=div_slug, kind="RATCHET_CROSS",
                poke_key=f"ratchet:{div_slug}:{entry_row['id']}:{float(val):.6g}",
                summary=summary, severity="action",
                detail={"entry_id": entry_row["id"], "name": entry_row["name"], "old_anchor": old_anchor,
                        "new_value": float(val), "ratchet_gain_pct": round(ratchet_gain_pct, 4),
                        "ratchet_pct": ratchet_pct},
            )
    # 2. Meaningful improvement above L (or establishing the initial [T] baseline above L) resets Sutton plateau streak
    elif not is_rejection and belnap != "F" and not below_L and (
        anchor_just_set or (gain_pct is not None and gain_pct > sutton_eps)
    ):
        pm["plateau_streak"] = 0
        pm["plateau_entries"] = []
        pm["last_sutton_streak_escalated"] = 0
        pm["sutton_locked_regime"] = ""
        pm["sutton_locked_at"] = ""
        pm["last_gain_at"] = ts
        if pm.get("ratchet_anchor") is None and val is not None:
            pm["ratchet_anchor"] = float(val)
            pm["ratchet_anchor_entry"] = entry_row["id"]
    # 3. Plateau / zero-gain / rejection / flattening below L advances Sutton/Monkey-Bound saturation streak
    elif is_rejection or belnap == "F" or below_L or (gain_pct is not None and gain_pct <= sutton_eps):
        sig = f"{entry_row['id']}:{int(entry_row.get('obs_count') or 0)}:{int(bool(is_rejection))}:{belnap}:{int(below_L)}"
        entries = list(pm.get("plateau_entries") or [])
        if not entries or entries[-1].get("sig") != sig:
            streak = int(pm.get("plateau_streak") or 0) + 1
            entries.append({
                "sig": sig, "id": entry_row["id"], "name": entry_row["name"],
                "value": val, "gain_pct": round(gain_pct, 4) if gain_pct is not None else None,
                "below_L": below_L, "state": "F" if is_rejection else belnap, "at": ts,
            })
            pm["plateau_streak"] = streak
            pm["plateau_entries"] = entries[-6:]
            if streak >= sutton_runs and cfg.get("sutton_regime_gate"):
                pm["sutton_locked_regime"] = (div_row.get("current_regime") or "__default__").strip()
                pm["sutton_locked_at"] = ts
            # Fire SUTTON_BOUND_ESCALATE ONCE per regime/plateau until cleared (never spam streak 3, 4, ..., 19!)
            if poker_active and streak >= sutton_runs and int(pm.get("last_sutton_streak_escalated") or 0) == 0:
                pm["last_sutton_streak_escalated"] = streak
                open_hl = [d["slug"] for d in _active_high_leverage_divisions(store, project, cfg) if d["empty"]]
                unported = [r["name"] for r in store.q(
                    "SELECT name FROM league_pockets WHERE project=? AND status='UNPORTED_CARRYOVER' ORDER BY updated_at DESC LIMIT 4",
                    (project,),
                )]
                recent_s = ", ".join(
                    f"{x['name']}({x['state']}"
                    + (f",{x['gain_pct']:+.2f}%" if x.get("gain_pct") is not None else "")
                    + (",below_L" if x.get("below_L") else "") + ")"
                    for x in entries[-min(streak, 4):]
                )
                hl_s = ", ".join(open_hl[:4]) if open_hl else "none"
                l_s = f", corridor L={corridor_L:g}" if corridor_L is not None else ""
                up_s = f"; UNPORTED_CARRYOVER=[{', '.join(unported)}]" if unported else ""
                summary = (
                    f"[SUTTON_BOUND_ESCALATE] {project}/{div_slug}: {streak} consecutive zero-gain/below-L runs "
                    f"({recent_s}; threshold >{sutton_eps:g}%{l_s}). Stop micro-polishing this saturated vein — "
                    f"collaborate with owner on the next high-value target for FieldEffect/CantorianGym "
                    f"(open pockets: {hl_s}{up_s}). Clear via `sb league regime {div_slug} <new>` or `sb league poker reset {div_slug}`."
                )
                poked = _enqueue_poke(
                    store, project, division=div_slug, kind="SUTTON_BOUND_ESCALATE",
                    poke_key=f"sutton:{div_slug}:{streak}",
                    summary=summary, severity="escalate",
                    notify_owner=bool(cfg.get("notify_owner_on_sutton", True)),
                    detail={"division": div_slug, "streak": streak, "threshold_runs": sutton_runs,
                            "min_gain_pct": sutton_eps, "below_L": below_L, "corridor_L": corridor_L,
                            "recent": entries[-min(streak, 4):], "open_high_leverage": open_hl,
                            "unported_carryover": unported},
                )

    meta["poker"] = pm
    store.x("UPDATE league_divisions SET metadata_json=?, updated_at=? WHERE id=?",
            (json.dumps(meta, sort_keys=True), ts, div_row["id"]))
    if cfg["configured"] and cfg["enabled"] and cfg.get("telescope_enabled", True) and cfg.get("env_mode") in ("closed", "high_info"):
        _step_telescope_locked(store, project, trigger="receipt", force=True)
    return poked


def _norm_verification_scope(raw, *, default="general"):
    """Normalize explicit verification scope: parity_only | priced_promotion | general."""
    s = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not s:
        return default
    s = VERIFICATION_SCOPE_ALIASES.get(s, s)
    if s not in VERIFICATION_SCOPES:
        raise ValueError(f"verification_scope must be one of {VERIFICATION_SCOPES} (got {raw!r})")
    return s


def watch_prereq_job(store, project, job_id, *, division="*", next_action="", verification_scope="general",
                     input_key="", harness_key="", ref_role="", actor="owner"):
    """Register a verified Switchboard job_id for deterministic Host Poker notification on completion/failure."""
    ensure_schema(store)
    jid = (job_id or "").strip()
    if not jid:
        raise ValueError("job_id is required")
    div = (division or "*").strip()
    if div != "*":
        div = _norm_slug(div, "division")
    vscope = _norm_verification_scope(verification_scope, default="general")
    ikey = " ".join(str(input_key or "").split()).strip()[:80]
    hkey = " ".join(str(harness_key or "").split()).strip()[:80]
    rrole = str(ref_role or "").strip().lower()
    if rrole not in WATCH_REF_ROLES:
        raise ValueError(f"ref_role must be one of {WATCH_REF_ROLES[1:]} (got {ref_role!r})")
    if not jid.startswith("job-"):
        is_div = bool(store.one("SELECT 1 n FROM league_divisions WHERE project=? AND slug=?", (project, jid)))
        hint = " (matches an existing division slug, not a job_id)" if is_div else " (expected Switchboard job id 'job-...')"
        raise ValueError(f"INVALID_WATCH_JOB_ID: {jid!r} is not a valid Switchboard job_id{hint}")
    job_row = store.one("SELECT id, project, state, name FROM jobs WHERE id=?", (jid,))
    if not job_row:
        raise LookupError(f"UNKNOWN_WATCH_JOB_ID: job {jid!r} not found in Switchboard jobs table (orphan watch refused)")
    if job_row["project"] != project:
        raise PermissionError(
            f"MISBOUND_WATCH_JOB_ID: job {jid!r} belongs to project {job_row['project']!r}, not {project!r}"
        )
    nxt = " ".join(str(next_action or "").split())[:300]
    ts = now()
    wid = f"pw-{secrets.token_hex(4)}"
    with _LOCK:
        store.x(
            "INSERT INTO league_poker_watches(id,project,job_id,division,next_action,verification_scope,"
            "input_key,harness_key,ref_role,created_by,created_at,fired_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,'') "
            "ON CONFLICT(project,job_id) DO UPDATE SET division=excluded.division, next_action=excluded.next_action, "
            "verification_scope=excluded.verification_scope, input_key=excluded.input_key, "
            "harness_key=excluded.harness_key, ref_role=excluded.ref_role, created_by=excluded.created_by, fired_at=''",
            (wid, project, jid, div, nxt, vscope, ikey, hkey, rrole, actor, ts),
        )
        row = store.one("SELECT * FROM league_poker_watches WHERE project=? AND job_id=?", (project, jid))
    return dict(row)


def unwatch_prereq_job(store, project, ident, *, reason="", actor="owner"):
    """Retire/remove a prerequisite job watch by watch_id (pw-...) or job_id scoped to `project`."""
    ensure_schema(store)
    key = str(ident or "").strip()
    if not key:
        raise ValueError("watch_id or job_id is required")
    rsn = " ".join(str(reason or "").split()).strip()[:240]
    ts = now()
    with _LOCK:
        row = store.one(
            "SELECT * FROM league_poker_watches WHERE project=? AND (id=? OR job_id=?) ORDER BY fired_at='' DESC, created_at DESC LIMIT 1",
            (project, key, key),
        )
        if not row:
            raise LookupError(f"unknown poker watch {key!r} on project {project!r}")
        store.x("DELETE FROM league_poker_watches WHERE id=? AND project=?", (row["id"], project))
        _log_event(
            store, project, row["division"], row["id"], "poker_unwatch",
            "OPEN" if not row["fired_at"] else "FIRED", "REMOVED", actor,
            {"job_id": row["job_id"], "reason": rsn},
        )
    return {"removed": True, "watch": dict(row), "reason": rsn, "removed_at": ts}


def prune_orphan_watches(store, project, *, dry_run=False, actor="owner"):
    """Identify and remove open watches on `project` whose job_id is invalid or missing/misbound in `jobs`."""
    ensure_schema(store)
    ts = now()
    orphans = []
    with _LOCK:
        rows = store.q(
            "SELECT * FROM league_poker_watches WHERE project=? AND fired_at='' ORDER BY created_at ASC",
            (project,),
        )
        for w in rows:
            jid = w["job_id"]
            why = ""
            if not str(jid or "").startswith("job-"):
                why = "invalid_job_id_format"
            else:
                j = store.one("SELECT id, project FROM jobs WHERE id=?", (jid,))
                if not j:
                    why = "unknown_job_id"
                elif j["project"] != project:
                    why = f"wrong_project:{j['project']}"
            if why:
                orphans.append({**dict(w), "orphan_reason": why})
                if not dry_run:
                    store.x("DELETE FROM league_poker_watches WHERE id=? AND project=?", (w["id"], project))
                    _log_event(
                        store, project, w["division"], w["id"], "poker_watch_pruned",
                        "OPEN", "PRUNED", actor, {"job_id": jid, "orphan_reason": why},
                    )
    return {
        "project": project,
        "dry_run": bool(dry_run),
        "pruned_count": len(orphans),
        "pruned": orphans,
        "pruned_at": ts,
    }


def ack_poke(store, project, poke_id, *, note="", actor="owner"):
    """Acknowledge a Host Poker event (marks it handled)."""
    ensure_schema(store)
    pid = (poke_id or "").strip()
    if not pid:
        raise ValueError("poke_id is required")
    ts = now()
    with _LOCK:
        row = store.one("SELECT * FROM league_pokes WHERE id=?", (pid,))
        if not row:
            raise LookupError(f"unknown poke {pid!r}")
        if project and row["project"] != project:
            raise PermissionError(f"poke {pid!r} belongs to project {row['project']!r}, not {project!r}")
        store.x("UPDATE league_pokes SET acked_at=?, acked_by=?, ack_note=? WHERE id=?",
                (ts, actor, (note or "").strip()[:300], pid))
        row2 = store.one("SELECT * FROM league_pokes WHERE id=?", (pid,))
    return _poke_view(row2)


def reset_plateau(store, project, division, *, note="", actor="owner"):
    """Reset a division's Sutton/Monkey-Bound plateau counter after choosing a new high-value target."""
    ensure_schema(store)
    slug = _norm_slug(division, "division")
    ts = now()
    with _LOCK:
        div = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, slug))
        if not div:
            raise LookupError(f"unknown division {slug!r} on project {project!r}")
        meta = _json_loads(div.get("metadata_json"), {})
        pm = dict(meta.get("poker") or {})
        old_streak = int(pm.get("plateau_streak") or 0)
        pm["plateau_streak"] = 0
        pm["plateau_entries"] = []
        pm["last_sutton_streak_escalated"] = 0
        pm["sutton_locked_regime"] = ""
        pm["sutton_locked_at"] = ""
        meta["poker"] = pm
        store.x("UPDATE league_divisions SET metadata_json=?, updated_at=? WHERE id=?",
                (json.dumps(meta, sort_keys=True), ts, div["id"]))
        store.x(
            "UPDATE league_pokes SET acked_at=?, acked_by=?, ack_note=? "
            "WHERE project=? AND division=? AND kind='SUTTON_BOUND_ESCALATE' AND acked_at=''",
            (ts, actor, (note or "plateau reset")[:300], project, slug),
        )
        _log_event(store, project, slug, "", "poker_plateau_reset",
                   from_state=f"streak={old_streak}", to_state="streak=0", actor=actor, detail={"note": note})
    return {"project": project, "division": slug, "old_streak": old_streak, "plateau_streak": 0}


def _stale_high_leverage_slots(store, project, cfg, *, hub=None):
    """Return active bracket high-leverage / rho-pocket divisions that are idle/stale with no covering job."""
    stale_s = float(cfg.get("poker_stale_minutes") or 45.0) * 60.0
    now_s = time.time()
    hl_divs = _active_high_leverage_divisions(store, project, cfg)
    if not hl_divs:
        return []
    # Check active Switchboard jobs and chain tasks for this project
    act_jobs = store.q(
        "SELECT id, name, argv, host, state FROM jobs WHERE project=? AND state IN ('queued','running')",
        (project,),
    )
    act_chains = store.q(
        "SELECT id, name, argv, pool, state FROM chain_tasks WHERE project=? AND state IN ('queued','running')",
        (project,),
    )
    active_hay = " ".join(
        f"{r.get('name') or ''} {r.get('argv') or ''} {r.get('host') or ''}" for r in act_jobs
    ) + " " + " ".join(
        f"{r.get('name') or ''} {r.get('argv') or ''} {r.get('pool') or ''}" for r in act_chains
    )
    active_low = active_hay.lower()

    vast_active = False
    vast_credit_low = False
    if hub is not None and getattr(hub, "vast", None) is not None:
        try:
            vst = hub.vast.status()
            vast_active = bool((vst.get("active_slots") or 0) > 0)
            vast_credit_low = bool(vst.get("credit_low"))
        except Exception:
            pass

    stale = []
    for d in hl_divs:
        slug = d["slug"]
        slug_low = slug.lower()
        # Trophy/endgame milestones stay [EMPTY] until campaign end; only stale-poke brackets or explicit rho/pocket slots
        if d["kind"] == "milestone" and not any(k in slug_low for k in ("rho", "pocket")):
            continue
        if "vast" in slug_low and (vast_active or vast_credit_low):
            continue
        # Check if any active job/chain covers this division's meaningful tokens
        toks = [t for t in re.split(r"[^a-z0-9]+", slug_low) if len(t) >= 3 and t not in ("closed", "game", "gpu", "cpu")]
        if toks and any(t in active_low for t in toks):
            continue
        # Check last real experimental activity timestamp (exclude poker_* audit events!)
        div_row = store.one("SELECT updated_at FROM league_divisions WHERE project=? AND slug=?", (project, slug))
        last_ev = store.one(
            "SELECT at FROM league_events WHERE project=? AND division=? AND action NOT LIKE 'poker_%' ORDER BY id DESC LIMIT 1",
            (project, slug),
        )
        last_en = store.one("SELECT updated_at FROM league_entries WHERE project=? AND division=? ORDER BY updated_at DESC LIMIT 1", (project, slug))
        last_ts = max(
            epoch((div_row or {}).get("updated_at")),
            epoch((last_ev or {}).get("at")),
            epoch((last_en or {}).get("updated_at")),
        )
        idle_m = (now_s - last_ts) / 60.0 if last_ts else 9999.0
        if (now_s - last_ts) >= stale_s:
            stale.append({
                "slug": slug,
                "kind": d["kind"],
                "empty": d["empty"],
                "idle_minutes": round(idle_m, 1),
            })
    return stale


def poker_status(store, project, *, hub=None, limit=15):
    """Live deterministic Host Poker dashboard for `project`: config, watches, plateaus, stale slots, recent pokes."""
    ensure_schema(store)
    cfg = get_loop_config(store, project)
    divs = store.q("SELECT * FROM league_divisions WHERE project=? ORDER BY slug ASC", (project,))
    plateaus = []
    for d in divs:
        pm = (_json_loads(d.get("metadata_json"), {}) or {}).get("poker") or {}
        if pm:
            plateaus.append({
                "division": d["slug"],
                "ratchet_anchor": pm.get("ratchet_anchor"),
                "plateau_streak": int(pm.get("plateau_streak") or 0),
                "saturated": int(pm.get("plateau_streak") or 0) >= int(cfg.get("sutton_plateau_runs") or 2),
                "recent_entries": pm.get("plateau_entries") or [],
                "last_gain_at": pm.get("last_gain_at") or "",
            })
    watches = [dict(r) for r in store.q(
        "SELECT * FROM league_poker_watches WHERE project=? AND fired_at='' ORDER BY created_at DESC LIMIT 25",
        (project,),
    )]
    pokes = [_poke_view(r) for r in store.q(
        "SELECT * FROM league_pokes WHERE project=? ORDER BY created_at DESC LIMIT ?",
        (project, max(1, min(int(limit), 100))),
    )]
    stale = _stale_high_leverage_slots(store, project, cfg, hub=hub) if (cfg["configured"] and cfg["enabled"]) else []
    unacked_sutton = [p for p in pokes if p["kind"] == "SUTTON_BOUND_ESCALATE" and not p["acked_at"]]
    return {
        "project": project,
        "config": cfg,
        "env_mode": cfg["env_mode"],
        "corridor": _corridor_eval(store, project, cfg),
        "telescope": _telescope_view(cfg),
        "noah_ark": _noah_ark_schedule(store, project, cfg),
        "checkin": _fleet_checkin_state(store, project, cfg, hub=hub),
        "pockets": list_pockets(store, project),
        "watches": watches,
        "plateaus": plateaus,
        "stale_slots": stale,
        "unacked_sutton": unacked_sutton,
        "recent_pokes": pokes,
    }


TELESCOPE_TICK_STEP_MINUTES = 15.0  # bounded control step interval on fleet_tick (receipt events step immediately)


def _telescope_view(cfg):
    t_base = float(cfg.get("telescope_base_pct") or 1.5)
    t_win = float(cfg.get("telescope_window_pct") if cfg.get("telescope_window_pct") is not None else t_base)
    return {
        "enabled": bool(cfg.get("configured") and cfg.get("enabled") and cfg.get("telescope_enabled", True)
                        and cfg.get("env_mode") in ("closed", "high_info")),
        "window_pct": round(t_win, 2),
        "regime": cfg.get("telescope_regime") or "nominal",
        "scale": round(t_win / t_base, 4) if t_base > 0 else 1.0,
        "min_pct": float(cfg.get("telescope_min_pct") or 1.0),
        "base_pct": t_base,
        "max_pct": float(cfg.get("telescope_max_pct") or 3.5),
        "reason": cfg.get("telescope_reason") or "",
        "updated_at": cfg.get("telescope_updated_at") or "",
    }


def _step_telescope_locked(store, project, *, trigger="tick", force=False, dry_run=False, now_s=None):
    """Deterministic relational telescoping controller in [tel_min, tel_max] (default [1.0%, 3.5%], base=1.5%).

    - COOL (below L, SUTTON streak>=2 / unacked Sutton, or realized_gain/expected_mid < 0.75):
        w = min(tel_max, round(w * 1.25, 2))
    - HOT (Brine/volatility spike >=3 in 60m, above M/H, or ratio > 1.25):
        w = max(tel_min, round(w * 0.80, 2))
    - NOMINAL:
        w = round(clamp(0.8 * w + 0.2 * base, tel_min, tel_max), 2)
    """
    cfg = get_loop_config(store, project)
    tv = _telescope_view(cfg)
    if not tv["enabled"]:
        return tv
    cur_s = time.time() if now_s is None else float(now_s)
    last_ts = epoch(cfg.get("telescope_updated_at")) if cfg.get("telescope_updated_at") else 0.0
    if not force and trigger == "tick" and last_ts and (cur_s - last_ts) < TELESCOPE_TICK_STEP_MINUTES * 60.0:
        return tv

    t_min, t_base, t_max = tv["min_pct"], tv["base_pct"], tv["max_pct"]
    w = max(t_min, min(t_max, float(tv["window_pct"])))
    cev = _corridor_eval(store, project, cfg)
    band = cev.get("band") or "UNCONFIGURED"

    # realized_gain / expected_mid ratio when corridor baseline + M + current_value are present
    ratio = None
    if cev.get("configured") and cev.get("baseline") is not None and cev.get("M") is not None and cev.get("current_value") is not None:
        base_v = float(cev["baseline"])
        mid_v = float(cev["M"])
        cur_v = float(cev["current_value"])
        c_dir = cev.get("direction") or "min"
        exp_mid = (base_v - mid_v) if c_dir == "min" else (mid_v - base_v)
        realized = (base_v - cur_v) if c_dir == "min" else (cur_v - base_v)
        if exp_mid > 0:
            ratio = realized / exp_mid

    sutton_runs = int(cfg.get("sutton_plateau_runs") or 2)
    divs = store.q("SELECT metadata_json FROM league_divisions WHERE project=?", (project,))
    max_streak = max(
        (int(((_json_loads(d.get("metadata_json"), {}) or {}).get("poker") or {}).get("plateau_streak") or 0) for d in divs),
        default=0,
    )
    unacked_sutton = bool(store.one(
        "SELECT 1 n FROM league_pokes WHERE project=? AND kind='SUTTON_BOUND_ESCALATE' AND acked_at='' LIMIT 1",
        (project,),
    ))
    since_60m = iso_from_epoch(cur_s - 3600.0)
    brine_ev_n = int((store.one(
        "SELECT COUNT(*) n FROM league_events WHERE project=? AND at>=? "
        "AND action IN ('flea_brine_assumption','flea_inverse_brine','poker_seam_plank_cliff')",
        (project, since_60m),
    ) or {}).get("n") or 0)
    brine_ng_n = int((store.one(
        "SELECT COUNT(*) n FROM league_nogoods WHERE project=? AND active=1 AND created_at>=? AND brine_hard=0",
        (project, since_60m),
    ) or {}).get("n") or 0)
    brine_spike = max(brine_ev_n, brine_ng_n)

    hot_reasons = []
    if brine_spike >= 3:
        hot_reasons.append(f"brine_spike={brine_spike}/60m")
    if band in ("M_TO_H", "ABOVE_H"):
        hot_reasons.append(f"corridor_{band}")
    if ratio is not None and ratio > 1.25:
        hot_reasons.append(f"ratio={ratio:.2f}>1.25")

    cool_reasons = []
    if band == "BELOW_L":
        cool_reasons.append("corridor_BELOW_L")
    if unacked_sutton or max_streak >= sutton_runs:
        cool_reasons.append(f"sutton_streak={max_streak}" + ("+unacked" if unacked_sutton else ""))
    if ratio is not None and ratio < 0.75:
        cool_reasons.append(f"ratio={ratio:.2f}<0.75")

    # Safety-first precedence: volatility/Brine spike narrows (HOT); else COOL widens; else HOT narrows; else mean-revert NOMINAL.
    if brine_spike >= 3:
        regime = "hot"
        new_w = max(t_min, round(w * 0.80, 2))
        reasons = hot_reasons
    elif cool_reasons:
        regime = "cool"
        new_w = min(t_max, round(w * 1.25, 2))
        reasons = cool_reasons
    elif hot_reasons:
        regime = "hot"
        new_w = max(t_min, round(w * 0.80, 2))
        reasons = hot_reasons
    else:
        regime = "nominal"
        new_w = round(max(t_min, min(t_max, 0.8 * w + 0.2 * t_base)), 2)
        reasons = ["mean_revert_nominal"]

    reason_s = ", ".join(reasons)[:240]
    ts = iso_from_epoch(cur_s) if now_s is not None else now()
    scale = round(new_w / t_base, 4) if t_base > 0 else 1.0
    out = {
        "enabled": True,
        "window_pct": new_w,
        "regime": regime,
        "scale": scale,
        "min_pct": t_min,
        "base_pct": t_base,
        "max_pct": t_max,
        "ratio": round(ratio, 4) if ratio is not None else None,
        "brine_spike_60m": brine_spike,
        "reason": reason_s,
        "updated_at": ts,
    }
    if not dry_run:
        store.x(
            "UPDATE league_loop_config SET telescope_window_pct=?, telescope_regime=?, telescope_reason=?, "
            "telescope_updated_at=? WHERE project=?",
            (new_w, regime, reason_s, ts, project),
        )
    return out


def step_telescope(store, project, *, trigger="manual", force=True, dry_run=False, now_s=None):
    """Run one deterministic relational telescoping controller step for `project`."""
    ensure_schema(store)
    with _LOCK:
        return _step_telescope_locked(store, project, trigger=trigger, force=force, dry_run=dry_run, now_s=now_s)


def _fleet_checkin_state(store, project, cfg=None, *, hub=None):
    """Snapshot of active local+Vast runs and next Host-maintained check-in window (`--checkin-min`)."""
    cfg = cfg or get_loop_config(store, project)
    interval_m = float(cfg.get("checkin_minutes") or 0.0)
    enabled = bool(cfg["configured"] and cfg["enabled"] and cfg["poker_enabled"] and interval_m > 0.0)
    jobs_active = store.q(
        "SELECT id, name, host, state FROM jobs WHERE project=? AND state IN ('running','queued') "
        "ORDER BY (state='running') DESC, created_at ASC LIMIT 25",
        (project,),
    )
    chains_active = store.q(
        "SELECT id, name, pool, state, job_id FROM chain_tasks WHERE project=? AND state IN ('running','queued') "
        "ORDER BY (state='running') DESC, priority ASC LIMIT 25",
        (project,),
    )
    running_jobs = [r for r in jobs_active if r["state"] == "running"]
    queued_jobs = [r for r in jobs_active if r["state"] == "queued"]
    running_chains = [r for r in chains_active if r["state"] == "running"]
    queued_chains = [r for r in chains_active if r["state"] == "queued"]

    vast_active = 0
    vast_low_util = []
    uses_vast = any("vast" in (d or "").lower() for d in (cfg.get("high_leverage_divisions") or ())) or (
        "vast" in (cfg.get("fast_lane_rule") or "").lower()
    )
    if hub is not None and getattr(hub, "vast", None) is not None:
        try:
            vst = hub.vast.status()
            owned = [s for s in (vst.get("slots") or []) if s.get("state") != "empty" and s.get("project") == project]
            ext = list(vst.get("external_instances") or []) if uses_vast else []
            vast_active = len(owned) + len(ext)
            idle_map = getattr(hub.vast, "_ext_idle_since", None)
            now_ep = time.time()
            for e in ext:
                gu = float(e.get("gpu_util") or 0.0)
                if gu >= 5.0:
                    continue
                if isinstance(idle_map, dict):
                    first_idle = idle_map.get(e.get("id"))
                    if first_idle is None or (now_ep - float(first_idle)) < 15.0 * 60.0:
                        continue
                vast_low_util.append(f"{e.get('id')}({gu:.0f}%)")
        except Exception:
            pass

    colab_sum = {}
    colab_active = 0
    uses_colab = any("colab" in (d or "").lower() for d in (cfg.get("high_leverage_divisions") or ())) or (
        "colab" in (cfg.get("fast_lane_rule") or "").lower()
    )
    try:
        from . import colab as _colab
        colab_snap = _colab.build_status_snapshot(store)
        ct = colab_snap["totals"]
        colab_sum = {
            "profiles": ct["profiles"],
            "balance_cu": ct["balance_cu"],
            "usage_rate_hr": ct["usage_rate_hr"],
            "active_assignments": ct["active_assignments"],
            "local_sessions": ct["local_sessions"],
            "orphan_count": ct["orphan_count"],
            "expiring_soon": ct["expiring_soon"],
            "unused_expiring": ct["unused_expiring"],
        }
        owned_c = [p for p in colab_snap["profiles"] if p.get("owner_project") == project]
        if owned_c:
            colab_active = sum(int(p.get("active_assignments") or 0) for p in owned_c)
        elif uses_colab:
            colab_active = int(ct.get("active_assignments") or 0)
    except Exception:
        colab_sum = {}

    active_total = len(running_jobs) + len(queued_jobs) + len(running_chains) + len(queued_chains) + vast_active + colab_active
    last_pk = store.one(
        "SELECT created_at FROM league_pokes WHERE project=? AND poke_key=? ORDER BY created_at DESC LIMIT 1",
        (project, f"checkin:{project}"),
    )
    last_at = (last_pk or {}).get("created_at") or ""
    mins_left = 0.0
    if last_at and interval_m > 0.0:
        mins_left = round(max(0.0, interval_m - (time.time() - epoch(last_at)) / 60.0), 1)
    return {
        "enabled": enabled,
        "interval_minutes": interval_m,
        "active_runs": active_total,
        "running_jobs": len(running_jobs),
        "queued_jobs": len(queued_jobs),
        "running_chains": len(running_chains),
        "queued_chains": len(queued_chains),
        "vast_active": vast_active,
        "vast_low_util": vast_low_util,
        "colab_active": colab_active,
        "colab": colab_sum,
        "sample_running": [f"{r['name']}@{r.get('host') or '-'}" for r in running_jobs[:4]],
        "last_checkin_at": last_at,
        "minutes_until_next": mins_left,
    }


def _noah_ark_schedule(store, project, cfg=None):
    """Compute titrated [NOAH_ARK_DISPATCH] cadence (3h high-signal -> 1.5h approaching plateau -> 1-1.25h valley/eta_hyp<0.50)."""
    cfg = cfg or get_loop_config(store, project)
    enabled = bool(cfg["configured"] and cfg["enabled"] and cfg["poker_enabled"]
                   and cfg.get("noah_ark_enabled", True) and cfg.get("env_mode") in ("closed", "high_info"))
    base_m = float(cfg.get("noah_ark_base_minutes") or 180.0)
    valley_m = float(cfg.get("noah_ark_valley_minutes") or 75.0)
    eta_floor = float(cfg.get("noah_ark_eta_floor") if cfg.get("noah_ark_eta_floor") is not None else 0.50)
    eta_hyp = cfg.get("noah_ark_last_eta_hyp")
    sutton_runs = int(cfg.get("sutton_plateau_runs") or 2)
    dove_cap = cfg.get("noah_ark_dove_fuel_cap") or "15m_or_1x_plank"

    divs = store.q("SELECT slug, metadata_json FROM league_divisions WHERE project=?", (project,))
    max_streak = 0
    for d in divs:
        pm = (_json_loads(d.get("metadata_json"), {}) or {}).get("poker") or {}
        st = int(pm.get("plateau_streak") or 0)
        if st > max_streak:
            max_streak = st
    unacked_sutton = bool(store.one(
        "SELECT 1 n FROM league_pokes WHERE project=? AND kind='SUTTON_BOUND_ESCALATE' AND acked_at='' LIMIT 1",
        (project,),
    ))
    cev = _corridor_eval(store, project, cfg)
    band = cev.get("band") or "UNCONFIGURED"

    valley_reasons = []
    if eta_hyp is not None and float(eta_hyp) < eta_floor:
        valley_reasons.append(f"eta_hyp={float(eta_hyp):.3f}<{eta_floor:g}")
    if unacked_sutton:
        valley_reasons.append("SUTTON_BOUND_ESCALATE_active")
    if max_streak >= sutton_runs:
        valley_reasons.append(f"plateau_streak={max_streak}>={sutton_runs}")
    if band == "BELOW_L" and max_streak >= 1:
        valley_reasons.append(f"corridor_BELOW_L+streak={max_streak}")

    if valley_reasons:
        regime = "valley_wtaf"
        # Severe dual-signal (eta_hyp<floor + sutton/BELOW_L) tightens to 60m (1h); otherwise valley_m (default 75m = 1.25h)
        severe = (eta_hyp is not None and float(eta_hyp) < eta_floor) and (unacked_sutton or band == "BELOW_L")
        interval_m = min(valley_m, 60.0) if severe else valley_m
    elif max_streak >= max(1, sutton_runs - 1) and band in ("BELOW_L", "L_TO_M"):
        regime = "approaching_valley"
        valley_reasons.append(f"{band}+streak={max_streak}/{sutton_runs}")
        interval_m = min(base_m, max(valley_m, 90.0))  # 1.5h approaching plateau
    else:
        regime = "high_signal"
        interval_m = base_m

    last_pk = store.one(
        "SELECT created_at FROM league_pokes WHERE project=? AND poke_key=? ORDER BY created_at DESC LIMIT 1",
        (project, f"noah_ark:{project}"),
    )
    last_at = (last_pk or {}).get("created_at") or ""
    mins_left = 0.0
    if last_at:
        elapsed_m = (time.time() - epoch(last_at)) / 60.0
        mins_left = round(max(0.0, interval_m - elapsed_m), 1)
    return {
        "enabled": enabled,
        "regime": regime,
        "interval_minutes": interval_m,
        "base_minutes": base_m,
        "valley_minutes": valley_m,
        "eta_hyp": eta_hyp,
        "eta_floor": eta_floor,
        "max_plateau_streak": max_streak,
        "corridor_band": band,
        "valley_reasons": valley_reasons,
        "dove_fuel_cap": dove_cap,
        "last_dispatched_at": last_at,
        "minutes_until_next": mins_left,
        "birds": [
            {"name": "Raven", "role": "Inverted VisorBird + M39 veto + FieldEffect boundary flux"},
            {"name": "Dove", "role": f"Greedy Flat-Grid Forager (hard let-it-die fuel cap={dove_cap}; returns verified Good or Brine/SeamPlank rebate)"},
        ],
    }


def _format_advisory_poke_lines(store, project, *, division=None):
    """Return `(suffix_text, advisory_refs)` with at most 2 read-only advisory lines for routine Host pokes (or `('', [])`)."""
    adv = list_advisories(store, project, division=division, limit=ADVISORY_MAX_SURFACED)
    items = (adv.get("advisories") or [])[:ADVISORY_MAX_SURFACED]
    if not items:
        return "", []
    lines = []
    refs = []
    total = len(items)
    for idx, a in enumerate(items, 1):
        cue = a.get("missing_witness") or a.get("next_check") or a.get("rationale") or ""
        cue_s = f" — {cue[:90]}" if cue else ""
        sc_s = f" [{a['verification_scope']}]" if a.get("verification_scope") and a["verification_scope"] != "general" else ""
        lines.append(
            f"[ADVISORY {idx}/{total} opt-in, no auto-launch/veto/spend] {a['id']} "
            f"({a['category']}, {a['tuple_arity']}-tuple{sc_s}): {a['title'][:80]}{cue_s} "
            f"| `sb league advisory accept-for-review {a['id']}` | `defer {a['id']}`"
        )
        refs.append({
            "id": a["id"], "external_id": a.get("external_id") or "", "category": a["category"],
            "title": a["title"], "tuple_arity": a["tuple_arity"],
            "verification_scope": a.get("verification_scope") or "general",
            "advisory_only": True,
        })
    return "\n" + "\n".join(lines), refs


def _build_noah_ark_poke(store, project, cfg, *, division=None, note="", force=False, dry_run=False):
    """Build and enqueue a titrated 2-bird [NOAH_ARK_DISPATCH] (Raven + Dove) Host poke."""
    sched = _noah_ark_schedule(store, project, cfg)
    div = division or ((cfg.get("corridor") or {}).get("division") or "*")
    why_s = (", ".join(sched["valley_reasons"]) if sched["valley_reasons"]
             else "high-signal corridor (Ants/Fleas fog-clearing EV primary)")
    eta_s = f" eta_hyp={sched['eta_hyp']:.3f}" if sched["eta_hyp"] is not None else ""
    tv = _telescope_view(cfg)
    tel_s = f" tel={tv['window_pct']:.2f}%({tv['regime']},scale={tv['scale']:.2f}x)" if tv["enabled"] else ""
    note_s = f" Note: {note}" if note else ""
    adv_txt, adv_refs = _format_advisory_poke_lines(store, project, division=(None if div == "*" else div))
    summary = (
        f"[NOAH_ARK_DISPATCH] {project}/{div} ({sched['regime']}, cadence={sched['interval_minutes']:g}m{eta_s}{tel_s}; {why_s}): "
        f"dispatch 2 birds: "
        f"(1) Raven [Inverted VisorBird + M39 veto + FieldEffect boundary flux]; "
        f"(2) Dove [Greedy Flat-Grid Forager, hard let-it-die fuel cap={sched['dove_fuel_cap']} -> return verified Good or Brine/SeamPlank rebate].{note_s}{adv_txt}"
    )
    poke_key = f"noah_ark:{project}:manual:{secrets.token_hex(3)}" if force else f"noah_ark:{project}"
    pk = _enqueue_poke(
        store, project, division=div, kind="NOAH_ARK_DISPATCH",
        poke_key=poke_key, summary=summary,
        severity="action" if sched["regime"] != "high_signal" else "info",
        detail={"schedule": sched, "telescope": tv, "birds": sched["birds"], "note": note, "advisories": adv_refs},
        cooldown_minutes=None if force else sched["interval_minutes"],
        dry_run=dry_run,
    )
    return pk, sched


def dispatch_noah_ark(store, project, b, *, actor="owner"):
    """Update optional Noah's Ark telemetry (eta_hyp / dove_fuel_cap) and dispatch/check a [NOAH_ARK_DISPATCH] pair."""
    ensure_schema(store)
    upd = {}
    if "eta_hyp" in b and b["eta_hyp"] is not None:
        upd["eta_hyp"] = b["eta_hyp"]
    if "dove_fuel_cap" in b and b["dove_fuel_cap"] is not None:
        upd["noah_ark_dove_fuel_cap"] = b["dove_fuel_cap"]
    if upd:
        cfg = set_loop_config(store, project, upd, actor=actor)
    else:
        cfg = get_loop_config(store, project)
    div = (b.get("division") or "").strip() or None
    if div and div != "*":
        div = _norm_slug(div, "division")
    pk, sched = _build_noah_ark_poke(
        store, project, cfg, division=div,
        note=(b.get("note") or "").strip()[:240],
        force=bool(b.get("force")),
        dry_run=bool(b.get("dry_run")),
    )
    return {"dispatched": pk is not None, "poke": pk, "schedule": sched}


# ---------- M92: 3-Band Corridor Spec & Carryover Pocket Registry ----------
def set_corridor(store, project, b, *, actor="owner"):
    """Set 3-band Corridor Spec (L/M/H targets, horizon, 2h check interval, rolling center trace) for `project`."""
    ensure_schema(store)
    cfg = get_loop_config(store, project)
    cur = dict(cfg.get("corridor") or {})
    div = (b.get("division") or cur.get("division") or "").strip()
    if div:
        div = _norm_slug(div, "division")
    direction = (b.get("direction") or cur.get("direction") or "").strip().lower()
    metric = (b.get("metric") or cur.get("metric") or "").strip()[:80]
    if div:
        drow = store.one("SELECT direction, primary_metric FROM league_divisions WHERE project=? AND slug=?", (project, div))
        if drow:
            direction = direction or drow["direction"] or "min"
            metric = metric or drow["primary_metric"] or ""
    direction = direction or "min"
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS} (got {direction!r})")
    low = _norm_float(b["L"] if "L" in b else b.get("low"), "L") if ("L" in b or "low" in b) else cur.get("L")
    mid = _norm_float(b["M"] if "M" in b else b.get("mid"), "M") if ("M" in b or "mid" in b) else cur.get("M")
    high = _norm_float(b["H"] if "H" in b else b.get("high"), "H") if ("H" in b or "high" in b) else cur.get("H")
    baseline = _norm_float(b.get("baseline"), "baseline") if "baseline" in b else cur.get("baseline")
    horizon_h = _norm_float(b.get("horizon_hours"), "horizon_hours")
    horizon_h = float(horizon_h) if horizon_h is not None else float(cur.get("horizon_hours") or 8.0)
    check_m = _norm_float(b.get("check_interval_minutes"), "check_interval_minutes")
    check_m = float(check_m) if check_m is not None else float(cur.get("check_interval_minutes") or 120.0)
    if not (0.5 <= horizon_h <= 168.0):
        raise ValueError("horizon_hours must be 0.5..168")
    if not (5.0 <= check_m <= 1440.0):
        raise ValueError("check_interval_minutes must be 5..1440")
    if low is not None and mid is not None and high is not None:
        if direction == "min" and not (high <= mid <= low):
            raise ValueError(f"for direction='min', corridor must satisfy H <= M <= L (got H={high}, M={mid}, L={low})")
        if direction == "max" and not (low <= mid <= high):
            raise ValueError(f"for direction='max', corridor must satisfy L <= M <= H (got L={low}, M={mid}, H={high})")
    corridor = {
        "division": div,
        "metric": metric,
        "direction": direction,
        "horizon_hours": horizon_h,
        "check_interval_minutes": check_m,
        "baseline": baseline,
        "L": low,
        "M": mid,
        "H": high,
        "L_label": (b.get("L_label") or cur.get("L_label") or "low floor")[:120],
        "M_label": (b.get("M_label") or cur.get("M_label") or "center -1.5% trace")[:120],
        "H_label": (b.get("H_label") or cur.get("H_label") or "high stretch")[:120],
        "updated_at": now(),
    }
    upd = {"corridor": corridor}
    if b.get("env_mode"):
        upd["env_mode"] = b["env_mode"]
    elif not cfg["configured"]:
        upd["env_mode"] = "closed"
    if b.get("ratchet_pct") is not None:
        upd["ratchet_pct"] = b["ratchet_pct"]
    cfg2 = set_loop_config(store, project, upd, actor=actor)
    _log_event(store, project, div or "*", "", "corridor_set", actor=actor,
               detail={"L": low, "M": mid, "H": high, "horizon_hours": horizon_h, "check_interval_minutes": check_m})
    return _corridor_eval(store, project, cfg2)


def _corridor_eval(store, project, cfg=None):
    """Evaluate current verified [T] receipts against the project's 3-band Corridor Spec (L/M/H + center trace)."""
    cfg = cfg or get_loop_config(store, project)
    corr = dict(cfg.get("corridor") or {})
    if not corr or all(corr.get(k) is None for k in ("L", "M", "H")):
        return {"configured": False, "env_mode": cfg["env_mode"], "band": "UNCONFIGURED"}
    div_slug = corr.get("division") or ""
    direction = corr.get("direction") or "min"
    low, mid, high = corr.get("L"), corr.get("M"), corr.get("H")
    # Locate best verified [T] receipt in the corridor division (or across high-leverage divisions)
    best_row = None
    ratchet_anchor = None
    if div_slug:
        drow = store.one("SELECT * FROM league_divisions WHERE project=? AND slug=?", (project, div_slug))
        if drow:
            pm = (_json_loads(drow.get("metadata_json"), {}) or {}).get("poker") or {}
            ratchet_anchor = pm.get("ratchet_anchor")
            if drow.get("trusted_champion_id"):
                best_row = store.one(
                    "SELECT * FROM league_entries WHERE id=? AND primary_value IS NOT NULL",
                    (drow["trusted_champion_id"],),
                )
        if not best_row:
            order = "ASC" if direction == "min" else "DESC"
            best_row = store.one(
                f"SELECT * FROM league_entries WHERE project=? AND division=? AND belnap='T' "
                f"AND primary_value IS NOT NULL ORDER BY primary_value {order} LIMIT 1",
                (project, div_slug),
            )
    else:
        order = "ASC" if direction == "min" else "DESC"
        best_row = store.one(
            f"SELECT * FROM league_entries WHERE project=? AND belnap='T' "
            f"AND primary_value IS NOT NULL ORDER BY primary_value {order} LIMIT 1",
            (project,),
        )

    cur_val = float(best_row["primary_value"]) if (best_row and best_row.get("primary_value") is not None) else None
    cur_entry = best_row["id"] if best_row else ""
    cur_name = best_row["name"] if best_row else ""

    if cur_val is None:
        band = "NO_RECEIPT"
        steering = "No verified [T] receipt yet; land first verified receipt into corridor division."
    else:
        if direction == "min":
            if high is not None and cur_val <= high:
                band = "ABOVE_H"
            elif mid is not None and cur_val <= mid:
                band = "M_TO_H"
            elif low is not None and cur_val <= low:
                band = "L_TO_M"
            elif low is not None:
                band = "BELOW_L"
            else:
                band = "TRACKING"
        else:
            if high is not None and cur_val >= high:
                band = "ABOVE_H"
            elif mid is not None and cur_val >= mid:
                band = "M_TO_H"
            elif low is not None and cur_val >= low:
                band = "L_TO_M"
            elif low is not None:
                band = "BELOW_L"
            else:
                band = "TRACKING"
        steering = {
            "ABOVE_H": "Cleared H stretch target; ratchet corridor L/M/H forward for next horizon.",
            "M_TO_H": "On center-to-high trace (M..H); lock [T], ratchet anchor, fire Bird/Flea toward H.",
            "L_TO_M": "In L..M band (below center M); steer back toward center -1.5% trace via high-leverage / carryover pockets.",
            "BELOW_L": "OFF-CORRIDOR BELOW L; halt micro-polish, check UNPORTED_CARRYOVER pockets, or escalate Sutton/Monkey-Bound with owner.",
            "TRACKING": "Tracking corridor receipts.",
        }[band]

    delta_vs_M = round(cur_val - float(mid), 6) if (cur_val is not None and mid is not None) else None
    tv = _telescope_view(cfg)
    return {
        "configured": True,
        "env_mode": cfg["env_mode"],
        **corr,
        "current_value": cur_val,
        "current_entry_id": cur_entry,
        "current_entry_name": cur_name,
        "ratchet_anchor": ratchet_anchor,
        "ratchet_pct": tv["window_pct"] if tv["enabled"] else float(cfg.get("ratchet_pct") or 1.5),
        "telescope": tv,
        "delta_vs_M": delta_vs_M,
        "band": band,
        "steering": steering,
    }


def corridor_status(store, project):
    """Return live 3-band Corridor Spec evaluation for `project`."""
    ensure_schema(store)
    return _corridor_eval(store, project, get_loop_config(store, project))


def _pocket_view(row):
    if not row:
        return None
    return {
        "id": row["id"],
        "project": row["project"],
        "division": row["division"],
        "name": row["name"],
        "status": row["status"],
        "base_ref": row.get("base_ref") or "",
        "expected_gain": row.get("expected_gain") or "",
        "receipt_path": row.get("receipt_path") or "",
        "receipt_sha256": row.get("receipt_sha256") or "",
        "job_id": row.get("job_id") or "",
        "attest_id": row.get("attest_id") or "",
        "entry_id": row.get("entry_id") or "",
        "merged_into": row.get("merged_into") or "",
        "falsified_reason": row.get("falsified_reason") or "",
        "tags": _json_loads(row.get("tags_json"), []),
        "note": row.get("note") or "",
        "actor": row.get("actor") or "owner",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def upsert_pocket(store, project, b, *, actor="owner"):
    """Register or update a verified [T] carryover pocket (stays ACTIVE until MERGED_INTO_CANDIDATE or FALSIFIED)."""
    ensure_schema(store)
    name = (b.get("name") or "").strip()[:140]
    if not name:
        raise ValueError("pocket name is required")
    div = (b.get("division") or "*").strip()
    if div != "*":
        div = _norm_slug(div, "division")
    status = (b.get("status") or "ACTIVE").strip().upper()
    if status not in POCKET_STATUSES:
        raise ValueError(f"status must be one of {POCKET_STATUSES} (got {status!r})")
    rp, rsha, jid, aid, _sec = _verify_receipt_links(
        store,
        receipt_path=b.get("receipt_path") or b.get("receipt") or "",
        receipt_sha256=b.get("receipt_sha256") or b.get("sha256") or "",
        job_id=b.get("job_id") or b.get("job") or "",
        attest_id=b.get("attest_id") or b.get("attest") or "",
        secondary={},
    )
    base_ref = (b.get("base_ref") or b.get("base") or "").strip()[:140]
    exp_gain = (b.get("expected_gain") or b.get("gain_text") or "").strip()[:120]
    entry_id = (b.get("entry_id") or b.get("entry") or "").strip()[:40]
    tags = _norm_tags(b.get("tags")) if b.get("tags") is not None else None
    note = (b.get("note") or "").strip()[:400]
    ts = now()
    with _LOCK:
        existing = store.one("SELECT * FROM league_pockets WHERE project=? AND name=?", (project, name))
        if existing:
            new_tags = json.dumps(tags) if tags is not None else (existing.get("tags_json") or "[]")
            store.x(
                "UPDATE league_pockets SET division=?, status=?, base_ref=?, expected_gain=?, receipt_path=?, "
                "receipt_sha256=?, job_id=?, attest_id=?, entry_id=?, tags_json=?, note=?, actor=?, updated_at=? WHERE id=?",
                (div if b.get("division") else existing["division"],
                 status if b.get("status") else existing["status"],
                 base_ref or existing["base_ref"],
                 exp_gain or existing["expected_gain"],
                 rp or existing["receipt_path"],
                 rsha or existing["receipt_sha256"],
                 jid or existing["job_id"],
                 aid or existing["attest_id"],
                 entry_id or existing["entry_id"],
                 new_tags,
                 note or existing["note"], actor, ts, existing["id"]),
            )
            pkid = existing["id"]
        else:
            pkid = f"pkt-{secrets.token_hex(4)}"
            store.x(
                "INSERT INTO league_pockets(id,project,division,name,status,base_ref,expected_gain,receipt_path,"
                "receipt_sha256,job_id,attest_id,entry_id,merged_into,falsified_reason,tags_json,note,actor,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'','',?,?,?,?,?)",
                (pkid, project, div, name, status, base_ref, exp_gain, rp, rsha, jid, aid, entry_id,
                 json.dumps(tags or []), note, actor, ts, ts),
            )
        _log_event(store, project, div, entry_id, "pocket_upsert", to_state=status, actor=actor,
                   detail={"pocket_id": pkid, "name": name, "base_ref": base_ref, "expected_gain": exp_gain})
        row = store.one("SELECT * FROM league_pockets WHERE id=?", (pkid,))
    return _pocket_view(row)


def list_pockets(store, project, *, division=None, include_closed=False):
    """List carryover pockets for `project` (by default ACTIVE and UNPORTED_CARRYOVER)."""
    ensure_schema(store)
    sql = "SELECT * FROM league_pockets WHERE project=?"
    params = [project]
    if division:
        sql += " AND division IN ('*', ?)"
        params.append(division)
    if not include_closed:
        sql += " AND status IN ('ACTIVE','UNPORTED_CARRYOVER')"
    sql += " ORDER BY CASE status WHEN 'UNPORTED_CARRYOVER' THEN 0 WHEN 'ACTIVE' THEN 1 ELSE 2 END, updated_at DESC"
    rows = [_pocket_view(r) for r in store.q(sql, params)]
    return {
        "project": project,
        "pockets": rows,
        "active_count": sum(1 for r in rows if r["status"] == "ACTIVE"),
        "unported_count": sum(1 for r in rows if r["status"] == "UNPORTED_CARRYOVER"),
    }


def mark_pocket(store, project, ident, action, b, *, actor="owner"):
    """Transition a pocket to MERGED_INTO_CANDIDATE (`merge`), FALSIFIED (`falsify`), or ACTIVE (`activate`)."""
    ensure_schema(store)
    ident = (ident or "").strip()
    if not ident:
        raise ValueError("pocket id or name is required")
    act = (action or "").strip().lower()
    ts = now()
    with _LOCK:
        row = store.one("SELECT * FROM league_pockets WHERE project=? AND (id=? OR name=?)", (project, ident, ident))
        if not row:
            raise LookupError(f"unknown pocket {ident!r} on project {project!r}")
        note = (b.get("note") or "").strip()[:400]
        if act == "merge":
            into = (b.get("merged_into") or b.get("into") or b.get("candidate") or "").strip()[:140]
            if not into:
                raise ValueError("--into <candidate> is required for pocket merge")
            new_st = "MERGED_INTO_CANDIDATE"
            store.x(
                "UPDATE league_pockets SET status=?, merged_into=?, note=?, actor=?, updated_at=? WHERE id=?",
                (new_st, into, note or row["note"], actor, ts, row["id"]),
            )
            detail = {"pocket_id": row["id"], "name": row["name"], "merged_into": into}
        elif act == "falsify":
            reason = (b.get("reason") or b.get("falsified_reason") or note or "").strip()[:400]
            if not reason:
                raise ValueError("--reason is required for pocket falsify")
            new_st = "FALSIFIED"
            store.x(
                "UPDATE league_pockets SET status=?, falsified_reason=?, note=?, actor=?, updated_at=? WHERE id=?",
                (new_st, reason, note or row["note"], actor, ts, row["id"]),
            )
            detail = {"pocket_id": row["id"], "name": row["name"], "reason": reason}
        elif act == "activate":
            new_st = "ACTIVE"
            base_ref = (b.get("base_ref") or b.get("base") or row["base_ref"]).strip()[:140]
            store.x(
                "UPDATE league_pockets SET status=?, base_ref=?, note=?, actor=?, updated_at=? WHERE id=?",
                (new_st, base_ref, note or row["note"], actor, ts, row["id"]),
            )
            detail = {"pocket_id": row["id"], "name": row["name"], "base_ref": base_ref}
        else:
            raise ValueError(f"unknown pocket action {action!r} (use merge|falsify|activate)")
        _log_event(store, project, row["division"], row["entry_id"], f"pocket_{act}",
                   from_state=row["status"], to_state=new_st, actor=actor, detail=detail)
        row2 = store.one("SELECT * FROM league_pockets WHERE id=?", (row["id"],))
    return _pocket_view(row2)


def _auto_rebase_pockets_locked(store, project, new_base, *, division=None, exclude_entry_id="", actor="owner"):
    """Flag all ACTIVE carryover pockets from older bases as UNPORTED_CARRYOVER on regime shift or base rebase."""
    cfg = get_loop_config(store, project)
    if cfg["configured"] and cfg.get("env_mode") == "open_fog":
        return {"base": new_base, "flagged": [], "poker_event": None}
    sql = "SELECT * FROM league_pockets WHERE project=? AND status='ACTIVE'"
    params = [project]
    if division and division != "*":
        sql += " AND division IN ('*', ?)"
        params.append(division)
    rows = store.q(sql, params)
    ts = now()
    flagged = []
    for r in rows:
        if r.get("base_ref") == new_base:
            continue
        if exclude_entry_id and r.get("entry_id") == exclude_entry_id:
            continue
        store.x(
            "UPDATE league_pockets SET status='UNPORTED_CARRYOVER', updated_at=? WHERE id=?",
            (ts, r["id"]),
        )
        flagged.append({"id": r["id"], "name": r["name"], "division": r["division"],
                        "expected_gain": r.get("expected_gain") or "", "old_base": r.get("base_ref") or ""})
        _log_event(store, project, r["division"], r["entry_id"], "pocket_unported_carryover",
                   from_state="ACTIVE", to_state="UNPORTED_CARRYOVER", actor=actor,
                   detail={"pocket_id": r["id"], "name": r["name"], "new_base": new_base})
    poker_ev = None
    if flagged and cfg["configured"] and cfg["enabled"] and cfg["poker_enabled"] and cfg.get("env_mode") in ("closed", "high_info"):
        names_s = ", ".join(
            f"{x['name']}" + (f"({x['expected_gain']})" if x["expected_gain"] else "")
            for x in flagged[:6]
        )
        summary = (
            f"[LEAGUE HOST POKE: UNPORTED_CARRYOVER] {project}: base/regime shifted to {new_base} leaving "
            f"{len(flagged)} proven pocket(s) UNPORTED_CARRYOVER: {names_s}. Port into new candidate "
            f"(`sb league pocket merge <id> --into {new_base}`) or falsify (`sb league pocket falsify <id> --reason ...`) — zero silent drops."
        )
        poker_ev = _enqueue_poke(
            store, project, division=division or "*", kind="UNPORTED_CARRYOVER",
            poke_key=f"carryover:{new_base}:{len(flagged)}",
            summary=summary, severity="action",
            detail={"new_base": new_base, "flagged": flagged},
        )
    return {"base": new_base, "flagged": flagged, "poker_event": poker_ev}


def rebase_pockets(store, project, new_base, *, division=None, actor="owner"):
    """Explicitly rebase `project` (or `division`) onto `new_base`, flagging older ACTIVE pockets UNPORTED_CARRYOVER."""
    ensure_schema(store)
    nb = (new_base or "").strip()[:140]
    if not nb:
        raise ValueError("new_base is required")
    div = None
    if division and division != "*":
        div = _norm_slug(division, "division")
    with _LOCK:
        return _auto_rebase_pockets_locked(store, project, nb, division=div, actor=actor)


# ---------- Additive League Board Advisory Nudger (strictly 1-2 bounded options; NO launch/veto/spend/publish/raw-data) ----------

def _scan_advisory_boundaries(obj, *, path="payload", depth=0):
    """Fail closed if an advisory payload tries to smuggle raw data blobs or launch/veto/spend/publish instructions."""
    if depth > 6:
        raise ValueError(f"ADVISORY_BOUNDARY_VIOLATION: nesting depth exceeded at {path}")
    if isinstance(obj, (bytes, bytearray)):
        raise ValueError(f"ADVISORY_BOUNDARY_VIOLATION: raw binary bytes forbidden at {path}")
    if isinstance(obj, str):
        if len(obj) > 1600:
            raise ValueError(f"ADVISORY_BOUNDARY_VIOLATION: string exceeds 1600 chars at {path} (metadata/rationale only, no raw data transfers)")
        low = obj.lstrip().lower()
        if low.startswith("data:") and ";base64," in low[:80]:
            raise ValueError(f"ADVISORY_BOUNDARY_VIOLATION: base64 data URI forbidden at {path}")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in ADVISORY_FORBIDDEN_KEYS:
                raise ValueError(
                    f"ADVISORY_BOUNDARY_VIOLATION: forbidden key {k!r} at {path} "
                    f"(strict boundaries: NO auto-launch, NO veto, NO spend, NO publication, NO raw data transfers)"
                )
            _scan_advisory_boundaries(v, path=f"{path}.{k}", depth=depth + 1)
        return
    if isinstance(obj, (list, tuple)):
        if len(obj) > 32:
            raise ValueError(f"ADVISORY_BOUNDARY_VIOLATION: list exceeds 32 items at {path}")
        for idx, v in enumerate(obj):
            _scan_advisory_boundaries(v, path=f"{path}[{idx}]", depth=depth + 1)


def _norm_tuple_chain(raw):
    """Validate and normalize a 3-, 4-, or 5-tuple advisory chain (strings or compact metadata dicts)."""
    if isinstance(raw, str):
        raw = [x.strip() for x in re.split(r"\s*(?:->|,|\|)\s*", raw) if x.strip()]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("tuple_chain must be a 3-, 4-, or 5-element list")
    n = len(raw)
    if n < ADVISORY_TUPLE_MIN or n > ADVISORY_TUPLE_MAX:
        raise ValueError(f"tuple_chain arity must be in [{ADVISORY_TUPLE_MIN}, {ADVISORY_TUPLE_MAX}] (got {n})")
    out = []
    for i, item in enumerate(raw):
        if isinstance(item, str):
            s = " ".join(item.split()).strip()
            if not s:
                raise ValueError(f"tuple_chain[{i}] must be non-empty")
            if len(s) > 240:
                raise ValueError(f"tuple_chain[{i}] exceeds 240 chars")
            out.append(s)
        elif isinstance(item, dict):
            if not item:
                raise ValueError(f"tuple_chain[{i}] dict must be non-empty")
            _scan_advisory_boundaries(item, path=f"tuple_chain[{i}]")
            enc = json.dumps(item, sort_keys=True, separators=(",", ":"), default=str)
            if len(enc.encode("utf-8")) > 360:
                raise ValueError(f"tuple_chain[{i}] metadata exceeds 360 bytes")
            out.append(item)
        else:
            raise ValueError(f"tuple_chain[{i}] must be a non-empty string or compact dict")
    return out


def _norm_advisory_traces(raw):
    """Validate bounded non-empty evidence traces (IDs, hashes, timestamps, rule refs — zero raw data blobs)."""
    if isinstance(raw, str):
        raw = [raw.strip()] if raw.strip() else []
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("evidence traces are required (non-empty list of 1..16 metadata/receipt/rule trace refs)")
    if len(raw) > ADVISORY_MAX_TRACES:
        raise ValueError(f"at most {ADVISORY_MAX_TRACES} evidence traces allowed per advisory (got {len(raw)})")
    out = []
    for i, tr in enumerate(raw):
        if isinstance(tr, str):
            s = " ".join(tr.split()).strip()
            if not s:
                raise ValueError(f"traces[{i}] must be non-empty")
            if len(s) > 360:
                raise ValueError(f"traces[{i}] exceeds 360 chars")
            out.append(s)
        elif isinstance(tr, dict):
            if not tr:
                raise ValueError(f"traces[{i}] dict must be non-empty")
            _scan_advisory_boundaries(tr, path=f"traces[{i}]")
            enc = json.dumps(tr, sort_keys=True, separators=(",", ":"), default=str)
            if len(enc.encode("utf-8")) > 480:
                raise ValueError(f"traces[{i}] exceeds 480 bytes")
            out.append(tr)
        else:
            raise ValueError(f"traces[{i}] must be a string or compact dict")
    return out


def _advisory_dedupe_key(project, division, category, tuple_chain):
    canon = json.dumps(
        {"p": project, "d": division, "c": category, "t": tuple_chain},
        sort_keys=True, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:24]


def _fmt_tuple_preview(tuple_chain):
    parts = []
    for step in (tuple_chain or ()):
        if isinstance(step, str):
            parts.append(step)
        elif isinstance(step, dict):
            parts.append(str(step.get("step") or step.get("label") or step.get("name") or step.get("id") or next(iter(step.values()), "")))
        else:
            parts.append(str(step))
    return " -> ".join(p[:42] for p in parts if p)


def _advisory_is_expired(row, now_ep=None):
    exp = str(row.get("expires_on") or "").strip()
    if not exp:
        return False
    now_s = time.time() if now_ep is None else now_ep
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp):
        # Date-only expires_on is inclusive through end of that UTC day
        exp_ep = epoch(exp + "T23:59:59Z")
    else:
        exp_ep = epoch(exp)
    return bool(exp_ep is not None and now_s > exp_ep)


def _norm_decision_meta(item):
    """Validate optional #1793 backward-from-decision fields + informational-only sin/cos/secant telemetry."""
    meta = {}
    ud = " ".join(str(item.get("unresolved_decision") or "").split()).strip()
    if ud:
        if len(ud) > 280:
            raise ValueError("unresolved_decision exceeds 280 chars")
        meta["unresolved_decision"] = ud
    mw = " ".join(str(item.get("missing_witness") or "").split()).strip()
    if mw:
        if len(mw) > 360:
            raise ValueError("missing_witness exceeds 360 chars")
        meta["missing_witness"] = mw
    ob = item.get("outcome_branches")
    if ob is not None:
        if isinstance(ob, dict):
            if len(ob) > 6:
                raise ValueError("outcome_branches dict exceeds 6 outcomes")
            _scan_advisory_boundaries(ob, path="outcome_branches")
            meta["outcome_branches"] = ob
        elif isinstance(ob, list):
            if len(ob) > 6:
                raise ValueError("outcome_branches list exceeds 6 outcomes")
            _scan_advisory_boundaries(ob, path="outcome_branches")
            meta["outcome_branches"] = ob
        else:
            raise ValueError("outcome_branches must be a list or dict (max 6 branches)")
    ca = str(item.get("coverage_action") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if ca:
        if ca not in ADVISORY_COVERAGE_ACTIONS:
            raise ValueError(f"coverage_action must be one of {ADVISORY_COVERAGE_ACTIONS[1:]} (got {ca!r})")
        meta["coverage_action"] = ca
    wj = str(item.get("watched_job_id") or "").strip()[:80]
    if wj:
        meta["watched_job_id"] = wj
    # Cheap sin/cos (dot/cross) and secant telemetry is STRICTLY informational only — never a hard hold or veto
    tel = item.get("telemetry_notes") if item.get("telemetry_notes") is not None else item.get("telemetry")
    if tel is not None:
        if not isinstance(tel, (dict, list)):
            raise ValueError("telemetry_notes must be a compact dict or list")
        _scan_advisory_boundaries(tel, path="telemetry_notes")
        enc = json.dumps(tel, sort_keys=True, default=str)
        if len(enc.encode("utf-8")) > 1024:
            raise ValueError("telemetry_notes exceeds 1024 bytes")
        meta["telemetry_notes"] = tel
        meta["telemetry_informational_only"] = True
    # Optional #1801 structured contradiction / impact / cost metadata (strictly typed; zero prose parsing)
    if isinstance(item.get("verified_contradiction"), bool):
        meta["verified_contradiction"] = item["verified_contradiction"]
    ceid = str(item.get("contradicts_entry_id") or "").strip()[:80]
    if ceid:
        meta["contradicts_entry_id"] = ceid
    cand_eid = str(item.get("candidate_entry_id") or "").strip()[:80]
    if cand_eid:
        meta["candidate_entry_id"] = cand_eid
    wref = " ".join(str(item.get("witness_ref") or "").split()).strip()[:120]
    if wref:
        meta["witness_ref"] = wref
    for bk in ("high_impact", "non_monetary_division", "foundational_upside", "corroborated"):
        if isinstance(item.get(bk), bool):
            meta[bk] = item[bk]
    conseq = " ".join(str(item.get("consequence") or "").split()).strip()[:240]
    if conseq:
        meta["consequence"] = conseq
    for num_k in ("paid_improvement", "net_paid_improvement", "index_overhead_net", "overhead_net", "materiality_floor", "foundational_delta"):
        nv = _parse_opt_float(item.get(num_k))
        if nv is not None:
            meta[num_k] = nv
    csum = item.get("cost_summary")
    if csum is not None:
        if not isinstance(csum, dict):
            raise ValueError("cost_summary must be a compact dict")
        _scan_advisory_boundaries(csum, path="cost_summary")
        if len(json.dumps(csum, sort_keys=True, default=str).encode("utf-8")) > 512:
            raise ValueError("cost_summary exceeds 512 bytes")
        meta["cost_summary"] = csum
    # Optional #1822 structured decision-reversal / both-choices-invalid cue metadata (zero prose parsing)
    dr = item.get("decision_reversal")
    if dr is not None:
        if not isinstance(dr, dict):
            raise ValueError("decision_reversal must be a compact dict")
        _scan_advisory_boundaries(dr, path="decision_reversal")
        if len(json.dumps(dr, sort_keys=True, default=str).encode("utf-8")) > 2048:
            raise ValueError("decision_reversal exceeds 2048 bytes")
        meta["decision_reversal"] = dr
    return meta


def _advisory_view(row):
    tc = _json_loads(row.get("tuple_json"), [])
    trs = _json_loads(row.get("traces_json"), [])
    dm = _json_loads(row.get("decision_meta_json"), {})
    if not isinstance(dm, dict):
        dm = {}
    return {
        "id": row["id"],
        "external_id": row.get("external_id") or "",
        "project": row["project"],
        "division": row["division"],
        "category": row["category"],
        "kind": row["category"],
        "family": row.get("family") or "",
        "title": row["title"],
        "tuple_chain": tc,
        "tuple_arity": int(row["tuple_arity"]),
        "tuple_preview": _fmt_tuple_preview(tc),
        "rationale": row["rationale"],
        "why": row["rationale"],
        "unresolved_decision": dm.get("unresolved_decision") or "",
        "missing_witness": dm.get("missing_witness") or "",
        "outcome_branches": dm.get("outcome_branches") if dm.get("outcome_branches") is not None else [],
        "coverage_action": dm.get("coverage_action") or "",
        "watched_job_id": dm.get("watched_job_id") or "",
        "telemetry_notes": dm.get("telemetry_notes"),
        "telemetry_informational_only": True,
        "verified_contradiction": bool(dm.get("verified_contradiction")) if isinstance(dm.get("verified_contradiction"), bool) else False,
        "contradicts_entry_id": dm.get("contradicts_entry_id") or "",
        "candidate_entry_id": dm.get("candidate_entry_id") or "",
        "witness_ref": dm.get("witness_ref") or "",
        "high_impact": bool(dm.get("high_impact")) if isinstance(dm.get("high_impact"), bool) else False,
        "consequence": dm.get("consequence") or "",
        "cost_summary": dm.get("cost_summary"),
        "decision_reversal": dm.get("decision_reversal"),
        "next_check": row.get("next_check") or "",
        "stop_if": row.get("stop_if") or "",
        "price": row.get("price_note") or "",
        "verification_scope": row.get("verification_scope") or "general",
        "expires_on": row.get("expires_on") or "",
        "as_of": row.get("as_of") or "",
        "scope": row.get("scope_label") or row["division"],
        "traces": trs,
        "evidence": trs,
        "confidence": row["confidence"],
        "priority": int(row["priority"]),
        "regime": row["regime"],
        "rule_id": row["rule_id"],
        "batch_id": row["batch_id"],
        "dedupe_key": row["dedupe_key"],
        "status": row["status"],
        "decision_by": row["decision_by"],
        "decision_at": row["decision_at"],
        "decision_note": row["decision_note"],
        "deferred_until": row["deferred_until"],
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "advisory_only": True,
        "boundaries": dict(ADVISORY_BOUNDARIES),
    }


def _advisory_mirror_path(store, project):
    """Return canonical SB-side read-only mirror path for `project`'s bounded advisory suite."""
    idx_dir = _index_dir(store)
    safe_p = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(project or "unknown"))
    return os.path.join(idx_dir, f"{safe_p}_advisories.json")


def _mirror_advisories_file(store, project):
    """Atomically mirror `project`'s active 1-2 bounded advisories in league_nudges_v1 + sb_league_advisory_v1 format."""
    try:
        idx_dir = _index_dir(store)
        os.makedirs(idx_dir, exist_ok=True)
        cur = list_advisories(store, project, limit=ADVISORY_MAX_SURFACED)
        options = []
        for a in cur["advisories"][:ADVISORY_MAX_SURFACED]:
            opt = {
                "id": a["external_id"] or a["id"],
                "advisory_id": a["id"],
                "kind": a["category"],
                "family": a["family"] or a["division"],
                "title": a["title"],
                "tuple_chain": a["tuple_chain"],
                "why": a["rationale"],
                "next_check": a["next_check"],
                "stop_if": a["stop_if"],
                "evidence": a["traces"],
                "price": a["price"],
                "verification_scope": a["verification_scope"],
                "expires_on": a["expires_on"],
                "status": a["status"],
            }
            if a.get("unresolved_decision"):
                opt["unresolved_decision"] = a["unresolved_decision"]
            if a.get("missing_witness"):
                opt["missing_witness"] = a["missing_witness"]
            if a.get("outcome_branches"):
                opt["outcome_branches"] = a["outcome_branches"]
            if a.get("coverage_action"):
                opt["coverage_action"] = a["coverage_action"]
            if a.get("watched_job_id"):
                opt["watched_job_id"] = a["watched_job_id"]
            if a.get("telemetry_notes") is not None:
                opt["telemetry_notes"] = a["telemetry_notes"]
                opt["telemetry_informational_only"] = True
            options.append(opt)
        doc = {
            "schema": ADVISORY_NUDGES_SCHEMA,
            "sb_schema": ADVISORY_SCHEMA,
            "project": project,
            "as_of": (cur["advisories"][0]["as_of"] if cur["advisories"] and cur["advisories"][0].get("as_of") else now()),
            "scope": (cur["advisories"][0]["scope"] if cur["advisories"] and cur["advisories"][0].get("scope") else project),
            "advisory_only": True,
            "boundaries": dict(ADVISORY_BOUNDARIES),
            "open_total": cur["open_total"],
            "accepted_for_review_count": cur["accepted_for_review_count"],
            "deferred_count": cur["deferred_count"],
            "options": options,
        }
        doc["content_sha256"] = _canonical_sha256(doc)
        path = _advisory_mirror_path(store, project)
        _atomic_write_text(path, json.dumps(doc, indent=2, sort_keys=True) + "\n")
        return path
    except Exception:
        return ""


def push_advisories(store, project, payload, *, actor="owner"):
    """Ingest 1-2 bounded advisory 3/4/5-tuple recommendations onto `project`'s League Board (zero execution/veto/spend).

    Accepts both `sb_league_advisory_v1` (`advisories: [...]`) and `league_nudges_v1` (`options: [...]`).
    """
    ensure_schema(store)
    if not isinstance(payload, dict):
        raise ValueError("advisory payload must be a JSON object")
    raw_bytes = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    if len(raw_bytes) > ADVISORY_MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"ADVISORY_BOUNDARY_VIOLATION: payload {len(raw_bytes)}B exceeds {ADVISORY_MAX_PAYLOAD_BYTES}B cap "
            f"(metadata/rationales/traces only; NO raw data transfers)"
        )
    _scan_advisory_boundaries(payload)
    if payload.get("advisory_only") is False:
        raise ValueError("ADVISORY_BOUNDARY_VIOLATION: advisory_only must be true (NO auto-launch/veto/spend)")

    in_schema = str(payload.get("schema") or ADVISORY_SCHEMA).strip()
    is_nudges_v1 = (in_schema == ADVISORY_NUDGES_SCHEMA) or isinstance(payload.get("options"), list)
    if isinstance(payload.get("advisories"), list):
        raw_items = payload["advisories"]
    elif isinstance(payload.get("options"), list):
        raw_items = payload["options"]
    else:
        raw_items = [payload]
    if not raw_items:
        raise ValueError("at least 1 advisory recommendation is required")
    if len(raw_items) > ADVISORY_MAX_SURFACED:
        raise ValueError(
            f"ADVISORY_SUITE_CAP: at most {ADVISORY_MAX_SURFACED} bounded recommendations may be submitted "
            f"per advisory suite (got {len(raw_items)})"
        )

    scope_label = " ".join(str(payload.get("scope") or "").split()).strip()[:120]
    as_of = " ".join(str(payload.get("as_of") or "").split()).strip()[:64]
    raw_div = str(payload.get("division") or "").strip()
    if not raw_div and scope_label and SLUG_RX.fullmatch(scope_label):
        # Use scope as division if it already exists as a division slug; otherwise keep '*' and preserve scope_label
        if store.one("SELECT 1 n FROM league_divisions WHERE project=? AND slug=?", (project, scope_label)):
            raw_div = scope_label
    default_div = raw_div or "*"
    if default_div != "*":
        default_div = _norm_slug(default_div, "division")
    batch_id = str(payload.get("batch_id") or (f"nudge-{as_of[:19]}" if as_of else f"ab-{secrets.token_hex(4)}")).strip()[:80]
    replace_open = bool(payload.get("replace_open"))
    source = str(payload.get("source") or actor or "owner").strip()[:80]

    normalized = []
    seen_dk = set()
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"advisories[{idx}] must be an object")
        if item.get("advisory_only") is False:
            raise ValueError(f"ADVISORY_BOUNDARY_VIOLATION: advisories[{idx}].advisory_only must be true")
        div = str(item.get("division") or default_div or "*").strip() or "*"
        if div != "*":
            div = _norm_slug(div, "division")
        raw_cat = str(item.get("category") or item.get("kind") or "plausible_chain").strip().lower().replace("-", "_").replace(" ", "_")
        inferred_parity = raw_cat in ("parity_check", "parity", "correctness_parity")
        cat = ADVISORY_CATEGORY_ALIASES.get(raw_cat, raw_cat)
        if cat not in ADVISORY_CATEGORIES:
            raise ValueError(f"category/kind must map to one of {ADVISORY_CATEGORIES} (got {raw_cat!r})")
        title = " ".join(str(item.get("title") or "").split()).strip()
        if not title:
            raise ValueError(f"advisories[{idx}].title is required")
        if len(title) > 240:
            raise ValueError(f"advisories[{idx}].title exceeds 240 chars")
        raw_traces = item.get("traces")
        if raw_traces is None:
            raw_traces = item.get("evidence_traces") if item.get("evidence_traces") is not None else item.get("evidence")
        traces = _norm_advisory_traces(raw_traces)
        if is_nudges_v1 and item.get("tuple_chain") is None and item.get("tuple") is None and item.get("chain") is None and item.get("steps") is None:
            # league_nudges_v1 contract: 3..5 evidence links form the bounded 3/4/5-tuple evidence chain
            if not (ADVISORY_TUPLE_MIN <= len(traces) <= ADVISORY_TUPLE_MAX):
                raise ValueError(
                    f"league_nudges_v1 requires {ADVISORY_TUPLE_MIN}..{ADVISORY_TUPLE_MAX} evidence links "
                    f"(or an explicit 3..5 tuple_chain); got {len(traces)} evidence link(s)"
                )
            tchain = _norm_tuple_chain([
                (f"{t.get('id')}: {t.get('label')}" if isinstance(t, dict) and t.get("id") and t.get("label")
                 else (str(t.get("label") or t.get("id") or "") if isinstance(t, dict) else str(t)))
                for t in traces
            ])
        else:
            raw_tuple = item.get("tuple_chain")
            if raw_tuple is None:
                raw_tuple = item.get("tuple") if item.get("tuple") is not None else (
                    item.get("chain") if item.get("chain") is not None else item.get("steps")
                )
            tchain = _norm_tuple_chain(raw_tuple)
        rationale = " ".join(str(item.get("rationale") or item.get("why") or "").split()).strip()
        if len(rationale) < 5:
            raise ValueError(f"advisories[{idx}].rationale (or why) is required (>=5 chars)")
        if len(rationale) > 1200:
            raise ValueError(f"advisories[{idx}].rationale exceeds 1200 chars")
        conf = _norm_float(item.get("confidence"), "confidence")
        if conf is not None and not (0.0 <= conf <= 1.0):
            raise ValueError("confidence must be in [0.0, 1.0]")
        pri_raw = item.get("priority", 50 if idx == 0 else 55)
        try:
            pri = max(0, min(999, int(pri_raw)))
        except (TypeError, ValueError):
            raise ValueError(f"invalid priority {pri_raw!r}")
        regime = str(item.get("regime") or "").strip()[:120]
        ext_id = str(item.get("id") or item.get("external_id") or "").strip()[:80]
        rule_id = str(item.get("rule_id") or payload.get("rule_id") or ext_id or "").strip()[:80]
        family = " ".join(str(item.get("family") or "").split()).strip()[:120]
        next_check = " ".join(str(item.get("next_check") or "").split()).strip()[:360]
        stop_if = " ".join(str(item.get("stop_if") or "").split()).strip()[:360]
        price_note = " ".join(str(item.get("price") or item.get("price_note") or "").split()).strip()[:180]
        expires_on = " ".join(str(item.get("expires_on") or "").split()).strip()[:64]
        raw_vscope = item.get("verification_scope")
        if not raw_vscope and inferred_parity:
            raw_vscope = "parity_only"
        elif not raw_vscope and price_note:
            low_p = price_note.lower()
            if "parity" in low_p and ("not priced" in low_p or "raw-only" in low_p or "raw only" in low_p):
                raw_vscope = "parity_only"
        vscope = _norm_verification_scope(raw_vscope, default="general")
        dmeta = _norm_decision_meta(item)
        dk = str(item.get("dedupe_key") or "").strip()[:64] or _advisory_dedupe_key(project, div, cat, tchain)
        if dk in seen_dk:
            continue
        seen_dk.add(dk)
        normalized.append({
            "division": div, "category": cat, "title": title, "tuple_chain": tchain,
            "tuple_arity": len(tchain), "rationale": rationale, "traces": traces,
            "confidence": conf, "priority": pri, "regime": regime,
            "rule_id": rule_id, "external_id": ext_id, "family": family,
            "next_check": next_check, "stop_if": stop_if, "price_note": price_note,
            "verification_scope": vscope, "expires_on": expires_on,
            "as_of": as_of, "scope_label": scope_label, "decision_meta": dmeta, "dedupe_key": dk,
        })

    ts = now()
    now_ep = time.time()
    inserted, updated, skipped, superseded = [], [], [], []
    out_rows = []
    with _LOCK:
        if replace_open:
            sql = "SELECT id, dedupe_key FROM league_advisories WHERE project=? AND status='OPEN'"
            params = [project]
            if default_div != "*":
                sql += " AND division=?"
                params.append(default_div)
            for old in store.q(sql, params):
                if old["dedupe_key"] not in seen_dk:
                    store.x(
                        "UPDATE league_advisories SET status='SUPERSEDED', updated_at=? WHERE id=?",
                        (ts, old["id"]),
                    )
                    superseded.append(old["id"])

        for it in normalized:
            existing = store.one(
                "SELECT * FROM league_advisories WHERE project=? AND dedupe_key=? "
                "ORDER BY CASE status WHEN 'OPEN' THEN 0 WHEN 'ACCEPTED_FOR_REVIEW' THEN 1 WHEN 'DEFERRED' THEN 2 ELSE 3 END, updated_at DESC LIMIT 1",
                (project, it["dedupe_key"]),
            )
            if existing and existing["status"] == "ACCEPTED_FOR_REVIEW":
                skipped.append(existing["id"])
                out_rows.append(_advisory_view(existing))
                continue
            if existing and existing["status"] == "DEFERRED":
                du = existing.get("deferred_until") or ""
                du_ep = epoch(du) if du else None
                if du_ep is None or now_ep < du_ep:
                    skipped.append(existing["id"])
                    out_rows.append(_advisory_view(existing))
                    continue
                store.x(
                    "UPDATE league_advisories SET title=?, tuple_json=?, tuple_arity=?, rationale=?, traces_json=?, "
                    "confidence=?, priority=?, regime=?, rule_id=?, batch_id=?, external_id=?, family=?, "
                    "next_check=?, stop_if=?, price_note=?, verification_scope=?, expires_on=?, as_of=?, scope_label=?, "
                    "decision_meta_json=?, status='OPEN', deferred_until='', source=?, updated_at=? WHERE id=?",
                    (
                        it["title"], json.dumps(it["tuple_chain"], sort_keys=True), it["tuple_arity"],
                        it["rationale"], json.dumps(it["traces"], sort_keys=True),
                        it["confidence"], it["priority"], it["regime"], it["rule_id"],
                        batch_id, it["external_id"], it["family"], it["next_check"], it["stop_if"],
                        it["price_note"], it["verification_scope"], it["expires_on"], it["as_of"],
                        it["scope_label"], json.dumps(it["decision_meta"], sort_keys=True), source, ts, existing["id"],
                    ),
                )
                updated.append(existing["id"])
                out_rows.append(_advisory_view(store.one("SELECT * FROM league_advisories WHERE id=?", (existing["id"],))))
                continue
            if existing and existing["status"] == "OPEN":
                store.x(
                    "UPDATE league_advisories SET title=?, tuple_json=?, tuple_arity=?, rationale=?, traces_json=?, "
                    "confidence=?, priority=?, regime=?, rule_id=?, batch_id=?, external_id=?, family=?, "
                    "next_check=?, stop_if=?, price_note=?, verification_scope=?, expires_on=?, as_of=?, scope_label=?, "
                    "decision_meta_json=?, source=?, updated_at=? WHERE id=?",
                    (
                        it["title"], json.dumps(it["tuple_chain"], sort_keys=True), it["tuple_arity"],
                        it["rationale"], json.dumps(it["traces"], sort_keys=True),
                        it["confidence"], it["priority"], it["regime"], it["rule_id"],
                        batch_id, it["external_id"], it["family"], it["next_check"], it["stop_if"],
                        it["price_note"], it["verification_scope"], it["expires_on"], it["as_of"],
                        it["scope_label"], json.dumps(it["decision_meta"], sort_keys=True), source, ts, existing["id"],
                    ),
                )
                updated.append(existing["id"])
                out_rows.append(_advisory_view(store.one("SELECT * FROM league_advisories WHERE id=?", (existing["id"],))))
                continue

            aid = f"adv-{secrets.token_hex(4)}"
            store.x(
                "INSERT INTO league_advisories(id,project,division,category,title,tuple_json,tuple_arity,rationale,"
                "traces_json,confidence,priority,regime,rule_id,batch_id,external_id,family,next_check,stop_if,"
                "price_note,verification_scope,expires_on,as_of,scope_label,decision_meta_json,dedupe_key,status,source,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'OPEN',?,?,?)",
                (
                    aid, project, it["division"], it["category"], it["title"],
                    json.dumps(it["tuple_chain"], sort_keys=True), it["tuple_arity"],
                    it["rationale"], json.dumps(it["traces"], sort_keys=True),
                    it["confidence"], it["priority"], it["regime"], it["rule_id"],
                    batch_id, it["external_id"], it["family"], it["next_check"], it["stop_if"],
                    it["price_note"], it["verification_scope"], it["expires_on"], it["as_of"],
                    it["scope_label"], json.dumps(it["decision_meta"], sort_keys=True), it["dedupe_key"], source, ts, ts,
                ),
            )
            _log_event(
                store, project, it["division"], aid, "advisory_push", "", "OPEN", actor,
                {"category": it["category"], "tuple_arity": it["tuple_arity"], "rule_id": it["rule_id"],
                 "verification_scope": it["verification_scope"], "batch_id": batch_id},
            )
            inserted.append(aid)
            out_rows.append(_advisory_view(store.one("SELECT * FROM league_advisories WHERE id=?", (aid,))))

    mirror_path = _mirror_advisories_file(store, project)
    return {
        "schema": ADVISORY_NUDGES_SCHEMA if is_nudges_v1 else ADVISORY_SCHEMA,
        "sb_schema": ADVISORY_SCHEMA,
        "project": project,
        "batch_id": batch_id,
        "advisory_only": True,
        "boundaries": dict(ADVISORY_BOUNDARIES),
        "side_effects": dict(ADVISORY_NO_SIDE_EFFECTS),
        "mirror_path": mirror_path,
        "inserted": inserted,
        "updated": updated,
        "skipped_existing_decision": skipped,
        "superseded": superseded,
        "advisories": out_rows,
        "options": out_rows,
    }


def list_advisories(store, project, *, division=None, status="OPEN", include_all=False, limit=ADVISORY_MAX_SURFACED):
    """Return bounded active advisory suite (strictly <=2 OPEN unexpired options) or full audit history when include_all=True."""
    ensure_schema(store)
    div = None
    if division and division != "*":
        div = _norm_slug(division, "division")

    all_sql = "SELECT * FROM league_advisories WHERE project=?"
    all_params = [project]
    if div:
        all_sql += " AND division IN ('*', ?)"
        all_params.append(div)
    all_sql += (
        " ORDER BY CASE status WHEN 'OPEN' THEN 0 WHEN 'ACCEPTED_FOR_REVIEW' THEN 1 WHEN 'DEFERRED' THEN 2 ELSE 3 END, "
        "priority ASC, COALESCE(confidence, 0.0) DESC, updated_at DESC, id ASC"
    )
    rows = store.q(all_sql, all_params)
    now_ep = time.time()
    open_unexpired = [r for r in rows if r["status"] == "OPEN" and not _advisory_is_expired(r, now_ep)]
    accepted_n = sum(1 for r in rows if r["status"] == "ACCEPTED_FOR_REVIEW")
    deferred_n = sum(1 for r in rows if r["status"] == "DEFERRED")
    superseded_n = sum(1 for r in rows if r["status"] == "SUPERSEDED")
    expired_n = sum(1 for r in rows if r["status"] == "OPEN" and _advisory_is_expired(r, now_ep))

    st_norm = str(status or "OPEN").strip().upper()
    if include_all or st_norm == "ALL":
        eff_limit = max(1, min(int(limit or 25), 100))
        chosen = rows[:eff_limit]
    else:
        if st_norm not in ADVISORY_STATUSES:
            raise ValueError(f"status must be one of {ADVISORY_STATUSES} or ALL")
        if st_norm == "OPEN":
            eff_limit = max(1, min(int(limit or ADVISORY_MAX_SURFACED), ADVISORY_MAX_SURFACED))
            chosen = open_unexpired[:eff_limit]
        else:
            eff_limit = max(1, min(int(limit or 25), 50))
            chosen = [r for r in rows if r["status"] == st_norm][:eff_limit]

    items = [_advisory_view(r) for r in chosen]
    return {
        "schema": ADVISORY_SCHEMA,
        "nudges_schema": ADVISORY_NUDGES_SCHEMA,
        "project": project,
        "advisory_only": True,
        "boundaries": dict(ADVISORY_BOUNDARIES),
        "mirror_path": _advisory_mirror_path(store, project),
        "open_total": len(open_unexpired),
        "expired_open_count": expired_n,
        "surfaced_count": len(items),
        "accepted_for_review_count": accepted_n,
        "deferred_count": deferred_n,
        "superseded_count": superseded_n,
        "advisories": items,
        "options": items,
    }


def get_advisory(store, project, adv_id):
    """Return a single League Board advisory by id (or external_id) scoped to `project`."""
    ensure_schema(store)
    key = str(adv_id or "").strip()
    row = store.one(
        "SELECT * FROM league_advisories WHERE project=? AND (id=? OR external_id=?) ORDER BY updated_at DESC LIMIT 1",
        (project, key, key),
    )
    if not row:
        raise LookupError(f"unknown league advisory {adv_id!r} on project {project!r}")
    return _advisory_view(row)


def decide_advisory(store, project, adv_id, action, b=None, *, actor="owner"):
    """Record explicit non-executing `accept-for-review` or `defer` action on an advisory (zero launch/veto/spend/publish)."""
    ensure_schema(store)
    b = b or {}
    act = str(action or "").strip().lower().replace("_", "-")
    if act not in ("accept-for-review", "defer"):
        raise ValueError("action must be 'accept-for-review' or 'defer'")
    note = " ".join(str(b.get("note") or b.get("reason") or "").split()).strip()[:400]
    hours = b.get("hours")
    deferred_until = ""
    if act == "defer" and hours is not None and hours != "":
        h_val = float(hours)
        if not math.isfinite(h_val) or h_val <= 0 or h_val > 720:
            raise ValueError("defer hours must be > 0 and <= 720")
        deferred_until = iso_from_epoch(time.time() + h_val * 3600.0)

    new_status = "ACCEPTED_FOR_REVIEW" if act == "accept-for-review" else "DEFERRED"
    ts = now()
    key = str(adv_id or "").strip()
    with _LOCK:
        row = store.one(
            "SELECT * FROM league_advisories WHERE project=? AND (id=? OR external_id=?) ORDER BY updated_at DESC LIMIT 1",
            (project, key, key),
        )
        if not row:
            raise LookupError(f"unknown league advisory {adv_id!r} on project {project!r}")
        if row["status"] == "SUPERSEDED":
            raise ValueError(f"advisory {adv_id} is SUPERSEDED and cannot transition to {new_status}")
        prev = row["status"]
        store.x(
            "UPDATE league_advisories SET status=?, decision_by=?, decision_at=?, decision_note=?, "
            "deferred_until=?, updated_at=? WHERE id=?",
            (new_status, actor, ts, note, deferred_until if new_status == "DEFERRED" else "", ts, row["id"]),
        )
        _log_event(
            store, project, row["division"], row["id"], f"advisory_{act.replace('-', '_')}", prev, new_status, actor,
            {"note": note, "deferred_until": deferred_until, "side_effects": ADVISORY_NO_SIDE_EFFECTS},
        )
        updated_row = store.one("SELECT * FROM league_advisories WHERE id=?", (row["id"],))

    mirror_path = _mirror_advisories_file(store, project)
    return {
        **_advisory_view(updated_row),
        "action": act,
        "previous_status": prev,
        "mirror_path": mirror_path,
        "side_effects": dict(ADVISORY_NO_SIDE_EFFECTS),
    }


def _parse_opt_float(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip()
    if not s:
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _parse_opt_bool(val):
    if isinstance(val, bool):
        return val
    if val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes"):
            return True
        if s in ("false", "0", "no"):
            return False
    return None


def _parse_opt_nonneg_int(val):
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float):
        return int(val) if (math.isfinite(val) and val >= 0 and val.is_integer()) else None
    s = str(val).strip()
    if re.fullmatch(r"\d+", s):
        return int(s)
    return None


def _parse_explicit_cost(val):
    """Return ('number', float) or ('unknown', 'unknown') when explicitly declared; else (None, None) (never infer)."""
    if val is None or isinstance(val, bool):
        return None, None
    if isinstance(val, str) and val.strip().lower() == "unknown":
        return "unknown", "unknown"
    v = _parse_opt_float(val)
    if v is not None:
        return "number", v
    return None, None


def _fmt_cost_val(kind, val, unit=""):
    if kind == "number":
        return f"{val:g}" + (f" {unit}" if unit else "")
    return "unknown"


_METRIC_DIR_ALIASES = {
    "min": "min",
    "lower": "min",
    "lower_is_better": "min",
    "smaller_is_better": "min",
    "max": "max",
    "higher": "max",
    "higher_is_better": "max",
    "larger_is_better": "max",
}
_METRIC_UNIT_DIR_RX = re.compile(
    r"^(?P<base>.+?)\s*(?::|\()\s*(?P<dir>min|max|lower_is_better|higher_is_better|smaller_is_better|larger_is_better)\s*\)?$",
    re.IGNORECASE,
)


def _parse_metric_unit_and_direction(metric_unit, metric_direction=None):
    """Parse `(base_unit, direction)` requiring explicit 'min'|'max' direction (via metric_direction or metric_unit suffix).

    Returns `(None, None)` if unit is empty, direction is omitted/invalid, or metric_unit and metric_direction disagree.
    """
    raw_u = " ".join(str(metric_unit or "").split()).strip()
    if not raw_u:
        return None, None
    emb_dir = None
    base_u = raw_u
    m = _METRIC_UNIT_DIR_RX.match(raw_u)
    if m:
        base_u = m.group("base").strip()
        emb_dir = _METRIC_DIR_ALIASES.get(m.group("dir").strip().lower())
    exp_dir = None
    raw_d = str(metric_direction or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw_d:
        exp_dir = _METRIC_DIR_ALIASES.get(raw_d)
        if not exp_dir:
            return None, None
    if emb_dir and exp_dir and emb_dir != exp_dir:
        return None, None
    resolved_dir = exp_dir or emb_dir
    if not base_u or not resolved_dir:
        return None, None
    return base_u, resolved_dir


def _same_receipt_identity(sm, lg):
    """True when two Trigger 4 candidate records refer to the same entry or underlying receipt/job/attest."""
    se, le = sm["entry"], lg["entry"]
    if se["id"] == le["id"]:
        return True
    if sm.get("receipt_id") and lg.get("receipt_id") and sm["receipt_id"].lower() == lg["receipt_id"].lower():
        return True
    if se.get("receipt_sha256") and le.get("receipt_sha256") and se["receipt_sha256"] == le["receipt_sha256"]:
        return True
    if se.get("receipt_path") and le.get("receipt_path"):
        if os.path.realpath(se["receipt_path"]) == os.path.realpath(le["receipt_path"]):
            return True
    if se.get("job_id") and le.get("job_id") and se["job_id"] == le["job_id"]:
        return True
    if se.get("attest_id") and le.get("attest_id") and se["attest_id"] == le["attest_id"]:
        return True
    return False


def _advisory_suppressed_by_existing(store, project, dedupe_key, now_ep):
    """True when `dedupe_key` already has an unexpired OPEN, ACCEPTED_FOR_REVIEW, or unexpired DEFERRED advisory."""
    rows = store.q(
        "SELECT status, deferred_until, expires_on FROM league_advisories "
        "WHERE project=? AND dedupe_key=? AND status IN ('OPEN','ACCEPTED_FOR_REVIEW','DEFERRED')",
        (project, dedupe_key),
    )
    for r in rows:
        st = r["status"]
        if st == "ACCEPTED_FOR_REVIEW":
            return True
        if st == "OPEN" and not _advisory_is_expired(r, now_ep):
            return True
        if st == "DEFERRED":
            du = r.get("deferred_until") or ""
            du_ep = epoch(du) if du else None
            if du_ep is None or now_ep < du_ep:
                return True
    return False


def produce_native_advisories(store, project, *, max_age_hours=24.0, dry_run=False):
    """Deterministic native bounded advisory producer invoked on existing `league.tick()` (zero new timers/pings/execution).

    Triggers strictly from fresh receipts and exact matched live watches (zero unsupported inference, cap=2):
      (1) 2+ fresh candidate comparisons (within the SAME division) missing a single same-input, same-harness
          reference already watched -> 1 watch_existing advisory.
      (2) Price-incomplete raw gain on a fresh receipt-backed entry -> 1 priced-review advisory.
      (3) Matched comparison group (project, division, input_key, harness_key, reference, horizon, family) with
          >=2 distinct receipt-backed variants (allowing provisional [U] for advisory review only) improving raw
          bytes while losing after numeric rent, with decode still pending -> 1 bounded read-only scout advisory.
    Suppresses duplicates across OPEN, ACCEPTED_FOR_REVIEW, and unexpired DEFERRED advisories.
    """
    ensure_schema(store)
    if not project or not has_league(store, project):
        return {
            "project": project, "dry_run": bool(dry_run), "slots_left": 0,
            "candidates": [], "emitted": [], "skipped_reason": "no_league",
            "side_effects": dict(ADVISORY_NO_SIDE_EFFECTS),
        }

    now_ep = time.time()
    cur = list_advisories(store, project, limit=ADVISORY_MAX_SURFACED)
    slots_left = max(0, ADVISORY_MAX_SURFACED - int(cur["open_total"]))
    if slots_left <= 0:
        return {
            "project": project, "dry_run": bool(dry_run), "slots_left": 0,
            "candidates": [], "emitted": [], "skipped_reason": "at_cap_2",
            "side_effects": dict(ADVISORY_NO_SIDE_EFFECTS),
        }

    cutoff = iso_from_epoch(now_ep - max(1.0, float(max_age_hours)) * 3600.0)
    fresh_entries = store.q(
        "SELECT e.*, d.direction AS div_direction, d.primary_metric AS div_metric "
        "FROM league_entries e LEFT JOIN league_divisions d ON d.project=e.project AND d.slug=e.division "
        "WHERE e.project=? AND e.updated_at>=? AND e.belnap IN ('T','B','U') "
        "ORDER BY e.updated_at DESC LIMIT 120",
        (project, cutoff),
    )
    parsed_entries = []
    for e in fresh_entries:
        sec = _json_loads(e.get("secondary_json"), {})
        parsed_entries.append((e, sec if isinstance(sec, dict) else {}))

    candidates = []

    # Trigger (1): 2+ candidate comparisons (strictly within the SAME division) missing a single same-input,
    # same-harness reference already watched -> watch_existing
    open_watches = store.q(
        "SELECT w.*, j.state AS job_state, j.name AS job_name, j.host AS job_host "
        "FROM league_poker_watches w JOIN jobs j ON j.id = w.job_id "
        "WHERE w.project=? AND w.fired_at='' AND j.project=? AND j.state IN ('running','queued') "
        "ORDER BY w.created_at ASC",
        (project, project),
    )
    best_watch_cand = None
    for w in open_watches:
        w_div = w["division"] or "*"
        w_jid = w["job_id"]
        w_in = str(w.get("input_key") or "").strip().lower()
        w_har = str(w.get("harness_key") or "").strip().lower()
        w_role = str(w.get("ref_role") or "").strip().lower()

        # Partition strictly by entry.division so wildcard watches (division="*") NEVER join across different divisions.
        matched_by_div = {}
        seen_eids = set()
        for e, sec in parsed_entries:
            if e["id"] in seen_eids or (e.get("job_id") or "") == w_jid:
                continue
            if w_div != "*" and e["division"] != w_div:
                continue
            e_in = str(sec.get("input_key") or sec.get("input") or sec.get("dataset") or "").strip().lower()
            e_har = str(sec.get("harness_key") or sec.get("harness") or sec.get("runner") or "").strip().lower()
            e_ref_job = str(sec.get("missing_ref_job") or sec.get("awaiting_ref_job") or "").strip()
            e_ref_st = str(sec.get("ref_status") or "").strip().lower()
            e_ref_ver = _parse_opt_bool(sec.get("ref_verified"))

            # Strict exact matching only (zero prose/fuzzy inference):
            # Path A: explicit missing_ref_job/awaiting_ref_job == watched job_id (and any specified input/harness keys agree).
            path_a = (
                bool(e_ref_job)
                and e_ref_job == w_jid
                and (not w_in or not e_in or e_in == w_in)
                and (not w_har or not e_har or e_har == w_har)
            )
            # Path B: explicit tagged reference/baseline watch with exact same (input_key, harness_key) + missing ref marker;
            # NEVER allowed to override an explicit contradictory missing_ref_job/awaiting_ref_job!
            path_b = (
                (not e_ref_job)
                and w_role in ("reference", "baseline")
                and bool(w_in) and bool(w_har)
                and e_in == w_in and e_har == w_har
                and (e_ref_st in ("missing", "pending", "awaiting_watch", "incomplete") or e_ref_ver is False)
            )
            if path_a or path_b:
                matched_by_div.setdefault(e["division"], []).append((e, sec))
                seen_eids.add(e["id"])

        for m_div, matched in matched_by_div.items():
            if len(matched) < 2:
                continue
            dk = hashlib.sha256(
                f"native-watch-existing:{project}:{m_div}:{w_jid}:{w_in}:{w_har}".encode("utf-8")
            ).hexdigest()[:24]
            if _advisory_suppressed_by_existing(store, project, dk, now_ep):
                continue
            if best_watch_cand is None or len(matched) > len(best_watch_cand[1]):
                best_watch_cand = (w, matched, dk, w_in, w_har, m_div)

    if best_watch_cand is not None and slots_left > 0:
        w, matched, dk, w_in, w_har, m_div = best_watch_cand
        scope_tag = f"{w_in}/{w_har}" if (w_in and w_har) else (w_in or w_har or m_div)
        traces = [{"id": w["id"], "label": f"watch {w['job_id']} ({w['job_state']} on {w.get('job_host') or '-'})"}]
        for me, _msec in matched[:4]:
            ref_id = me.get("job_id") or (me.get("receipt_sha256") or "")[:10] or me["belnap"]
            traces.append({"id": me["id"], "label": f"{me['name'][:48]} ({ref_id})"})
        candidates.append({
            "division": m_div,
            "category": "plausible_chain",
            "title": f"Watch existing reference {w['job_id']} before launching more {scope_tag} runs ({len(matched)} waiting)",
            "tuple_chain": [
                f"candidates:{len(matched)}",
                f"scope:{scope_tag}",
                f"watch_existing:{w['job_id']}",
                "compare_after_receipt",
            ],
            "rationale": (
                f"{len(matched)} fresh candidate comparison(s) in {m_div} await the same watched reference job "
                f"{w['job_id']} ({w['job_state']}, scope={scope_tag}). Watch the existing run instead of launching duplicate baselines."
            ),
            "traces": traces[:5],
            "priority": 15,
            "rule_id": "native-watch-existing-ref-v1",
            "verification_scope": w.get("verification_scope") or "general",
            "unresolved_decision": f"Compare {len(matched)} candidate(s) against awaited {scope_tag} reference {w['job_id']}",
            "missing_witness": f"Completed receipt from watched reference job {w['job_id']} ({scope_tag})",
            "outcome_branches": [
                {"outcome": f"{w['job_id']} exits 0 with receipt", "next_action": "Score paired delta across waiting candidates before queuing new probes"},
                {"outcome": f"{w['job_id']} fails or mismatches scope", "next_action": "Record failure/nogood and select replacement reference"},
            ],
            "coverage_action": "watch_existing",
            "watched_job_id": w["job_id"],
            "next_check": f"Wait for watched {w['job_id']} ({w['job_state']}) receipt, then compare against {', '.join(x[0]['id'] for x in matched[:3])}",
            "stop_if": f"{w['job_id']} completes and paired comparison closes",
            "dedupe_key": dk,
        })
        slots_left -= 1

    # Trigger (2): price-incomplete raw gain on a fresh receipt-backed entry -> emit ONE priced-review advisory
    if slots_left > 0:
        for e, sec in parsed_entries:
            if e["belnap"] not in ("T", "B") or not _has_receipt(e):
                continue
            direction = (e.get("div_direction") or "min").lower()
            raw_d = _parse_opt_float(sec.get("raw_delta") if "raw_delta" in sec else sec.get("raw_bytes_delta"))
            raw_g_num = _parse_opt_float(sec.get("raw_gain"))
            raw_g_bool = _parse_opt_bool(sec.get("raw_gain"))
            has_raw_gain = (
                (raw_d is not None and ((raw_d < 0) if direction == "min" else (raw_d > 0)))
                or (raw_g_num is not None and raw_g_num > 0)
                or (raw_g_bool is True)
            )
            if not has_raw_gain:
                continue
            # Fail closed if priced delta IS already present/complete
            priced_keys = ("priced_delta", "priced_2xs_delta", "net_priced_delta")
            if any(_parse_opt_float(sec.get(pk)) is not None for pk in priced_keys):
                continue
            p_st = str(sec.get("price_status") or "").strip().lower()
            p_comp = _parse_opt_bool(sec.get("priced_complete"))
            if p_st in ("complete", "verified", "done", "priced") or p_comp is True:
                continue
            raw_only_flag = _parse_opt_bool(sec.get("raw_only")) is True
            explicit_missing_priced_key = any(
                (pk in sec) and (sec.get(pk) is None or str(sec.get(pk)).strip().lower() in ("", "none", "null", "missing", "pending", "incomplete"))
                for pk in priced_keys
            )
            explicit_incomplete = (
                p_st in ("incomplete", "missing", "unpriced", "pending", "raw_only")
                or p_comp is False
                or raw_only_flag
                or explicit_missing_priced_key
            )
            if not explicit_incomplete:
                continue

            dk = hashlib.sha256(f"native-priced-review:{project}:{e['division']}:{e['id']}".encode("utf-8")).hexdigest()[:24]
            if _advisory_suppressed_by_existing(store, project, dk, now_ep):
                continue

            raw_s = f"{raw_d:+g}" if raw_d is not None else (f"+{raw_g_num:g}" if raw_g_num is not None else "raw_gain=true")
            rcpt_ref = e.get("job_id") or e.get("attest_id") or (e.get("receipt_sha256") or "")[:12] or "receipt"
            candidates.append({
                "division": e["division"],
                "category": "plausible_missed_gold",
                "title": f"Priced review needed for raw gain on {e['name']} ({raw_s}; price incomplete)",
                "tuple_chain": [
                    f"entry:{e['id']}",
                    f"raw_delta:{raw_s}",
                    "price_status:incomplete",
                    "priced_review_before_promote",
                ],
                "rationale": (
                    f"Fresh receipt-backed entry {e['name']} ({e['id']}) reports raw gain ({raw_s}) with incomplete "
                    f"priced accounting (price_status={p_st or 'incomplete'}). Verify full priced delta before treating as a priced win."
                ),
                "traces": [
                    {"id": e["id"], "label": f"{e['name'][:48]} raw={raw_s} price={p_st or 'incomplete'}"},
                    {"id": rcpt_ref, "label": f"receipt_ref {e.get('receipt_path') or rcpt_ref}"[:120]},
                    {"id": "native-priced-review-v1", "label": f"division={e['division']} updated={e['updated_at'][:19]}"},
                ],
                "priority": 20,
                "rule_id": "native-priced-review-v1",
                "verification_scope": "priced_promotion",
                "price": "price-incomplete raw gain (priced delta missing; NOT a priced-win promotion yet)",
                "unresolved_decision": f"Verify whether raw gain on {e['name']} ({e['id']}) holds under full priced accounting",
                "missing_witness": f"Completed priced delta receipt (e.g. 2xS / overhead-inclusive) for {e['name']} ({e['id']})",
                "outcome_branches": [
                    {"outcome": "Priced delta improves over baseline", "next_action": "Review for [T:CHAMP] promotion with priced receipt"},
                    {"outcome": "Overhead erases raw gain", "next_action": "Keep raw parity record only; do NOT promote as priced win"},
                ],
                "coverage_action": "new_probe",
                "next_check": f"Compute full priced delta for {e['id']} ({e['name']}) before promotion decision",
                "stop_if": "Priced delta recorded on receipt or entry falsified",
                "dedupe_key": dk,
            })
            slots_left -= 1
            break

    # Trigger (3): Explicit matched comparison group (project, division, input_key, harness_key, reference, horizon, family)
    # with >=2 distinct receipt-backed variants (allowing provisional [U] for advisory review ONLY) improving raw bytes
    # while losing after numeric rent, with decode still pending -> emit ONE bounded read-only scout advisory.
    if slots_left > 0:
        groups = {}  # (div, input_key, harness_key, reference, horizon, family) -> dict[variant_key -> rec]
        for e, sec in parsed_entries:
            if e["belnap"] not in ("U", "B", "T") or not _has_receipt(e):
                continue
            g_in = str(sec.get("input_key") or "").strip().lower()
            g_har = str(sec.get("harness_key") or "").strip().lower()
            g_ref = str(sec.get("reference") or sec.get("reference_id") or sec.get("control_ref") or "").strip().lower()
            g_hor = str(sec.get("horizon") or "").strip().lower()
            g_fam = str(sec.get("family") or "").strip().lower()
            if not (g_in and g_har and g_ref and g_hor and g_fam):
                continue
            direction = (e.get("div_direction") or "min").lower()
            raw_d = _parse_opt_float(sec.get("raw_delta") if "raw_delta" in sec else sec.get("raw_bytes_delta"))
            if raw_d is None:
                continue
            raw_improves = (raw_d < 0) if direction == "min" else (raw_d > 0)
            if not raw_improves:
                continue
            priced_d = None
            for pk in ("priced_delta", "priced_2xs_delta", "net_priced_delta", "rent_adjusted_delta"):
                pv = _parse_opt_float(sec.get(pk))
                if pv is not None:
                    priced_d = pv
                    break
            if priced_d is None:
                continue
            rent_loses = (priced_d > 0) if direction == "min" else (priced_d < 0)
            if not rent_loses:
                continue
            dec_st = str(sec.get("decode_status") or "").strip().lower()
            dec_pend = _parse_opt_bool(sec.get("decode_pending"))
            dec_ver = _parse_opt_bool(sec.get("decode_verified"))
            if dec_st in ("done", "verified", "complete", "passed", "failed") or dec_ver is True:
                continue
            is_decode_pending = (
                dec_st in ("pending", "running", "queued", "incomplete", "awaiting_decode", "in_progress")
                or dec_pend is True
                or dec_ver is False
            )
            if not is_decode_pending:
                continue
            v_key = str(sec.get("variant") or sec.get("arm") or e["name"] or e["id"]).strip().lower()
            tail_d = _parse_opt_float(
                sec.get("tail_delta") if "tail_delta" in sec else (
                    sec.get("last_interval_delta") if "last_interval_delta" in sec else sec.get("rebound_delta")
                )
            )
            gkey = (e["division"], g_in, g_har, g_ref, g_hor, g_fam)
            gmap = groups.setdefault(gkey, {})
            if v_key not in gmap:
                gmap[v_key] = {
                    "entry": e, "variant": str(sec.get("variant") or sec.get("arm") or e["name"]).strip(),
                    "raw_delta": raw_d, "priced_delta": priced_d, "tail_delta": tail_d, "direction": direction,
                }

        best_grp = None
        for gkey, vmap in groups.items():
            if len(vmap) < 2:
                continue
            g_div, g_in, g_har, g_ref, g_hor, g_fam = gkey
            dk = hashlib.sha256(
                f"native-raw-win-rent-loss:{project}:{g_div}:{g_in}:{g_har}:{g_ref}:{g_hor}:{g_fam}".encode("utf-8")
            ).hexdigest()[:24]
            if _advisory_suppressed_by_existing(store, project, dk, now_ep):
                continue
            vlist = list(vmap.values())
            if best_grp is None or len(vlist) > len(best_grp[1]):
                best_grp = (gkey, vlist, dk)

        if best_grp is not None:
            (g_div, g_in, g_har, g_ref, g_hor, g_fam), vlist, dk = best_grp
            raw_vals = [x["raw_delta"] for x in vlist]
            priced_vals = [x["priced_delta"] for x in vlist]
            raw_range = f"{min(raw_vals):+g}..{max(raw_vals):+g}"
            priced_range = f"{min(priced_vals):+g}..{max(priced_vals):+g}"
            rebounds = [
                {"variant": x["variant"], "tail_delta": x["tail_delta"]}
                for x in vlist
                if x["tail_delta"] is not None and ((x["tail_delta"] > 0) if x["direction"] == "min" else (x["tail_delta"] < 0))
            ]
            reb_parts = [f"{r['variant']}:{r['tail_delta']:+g}" for r in rebounds[:3]]
            reb_s = (
                f" Caution: tail rebound observed ({', '.join(reb_parts)}; informational only)."
                if reb_parts else ""
            )
            traces = [{
                "id": "native-raw-win-rent-loss-scout-v1",
                "label": f"group {g_in}/{g_har}/{g_hor}/{g_fam} ref={g_ref} ({len(vlist)} variants)",
            }]
            for x in vlist[:4]:
                ve = x["entry"]
                traces.append({
                    "id": ve["id"],
                    "label": f"{x['variant'][:28]}[{ve['belnap']}] raw={x['raw_delta']:+g} rent_net={x['priced_delta']:+g} decode=pending",
                })
            adv_item = {
                "division": g_div,
                "category": "plausible_missed_gold",
                "family": g_fam,
                "title": f"Scout lower-rent {g_fam} ({g_in}/{g_har}/{g_hor}): {len(vlist)} variants win raw ({raw_range}) but lose rent ({priced_range}); decode pending",
                "tuple_chain": [
                    f"group:{g_in}/{g_har}/{g_hor}/{g_fam}",
                    f"variants:{len(vlist)}(raw={raw_range})",
                    f"rent_loss:{priced_range}",
                    "decode_pending_scout",
                ],
                "rationale": (
                    f"{len(vlist)} distinct receipt-backed variants in matched group ({g_in}/{g_har}/{g_hor}/{g_fam} vs {g_ref}) "
                    f"improve raw ({raw_range}) while losing after numeric rent ({priced_range}) with decode still pending. "
                    f"Provisional [U] included for read-only advisory review only — ongoing verification continues; NOT a promotion.{reb_s}"
                ),
                "traces": traces[:5],
                "priority": 25,
                "rule_id": "native-raw-win-rent-loss-scout-v1",
                "verification_scope": "priced_promotion",
                "price": f"raw win ({raw_range}) outweighed by numeric rent ({priced_range}); decode pending — NOT a priced win",
                "unresolved_decision": f"Scout lower-rent/zero-rent {g_fam} direction on {g_in}/{g_har}/{g_hor} while pending decode completes",
                "missing_witness": f"Pending decode verification + lower-overhead {g_fam} variant holding raw gain without numeric rent loss vs {g_ref}",
                "outcome_branches": [
                    {"outcome": "Decode passes and lower-rent formulation flips net priced delta < 0", "next_action": "Review full priced + decoded receipt for promotion"},
                    {"outcome": "Decode fails or tail rebound erases raw gain", "next_action": "Defer/falsify family without launching additional variants"},
                ],
                "coverage_action": "new_probe",
                "next_check": f"Keep ongoing decode running; review whether a zero/lower-rent variant of {g_fam} can retain raw ({raw_range}) vs {g_ref}",
                "stop_if": "Pending decode fails, tail rebound erases raw gain, or rent floor remains irreducible",
                "dedupe_key": dk,
            }
            if rebounds:
                adv_item["telemetry_notes"] = {"tail_rebounds": rebounds[:4]}
            candidates.append(adv_item)
            slots_left -= 1

    # Trigger (4) (#1798): Project-scoped, OPT-IN retrospective shortlist-scale coverage miss review advisory.
    # Runs ONLY when league_loop_config.shortlist_scale_advisory=1 and slots_left > 0; leaves Triggers 1..3 unchanged.
    loop_cfg = get_loop_config(store, project)
    if slots_left > 0 and loop_cfg.get("shortlist_scale_advisory"):
        t4_rows = store.q(
            "SELECT e.*, d.direction AS div_direction FROM league_entries e "
            "LEFT JOIN league_divisions d ON d.project=e.project AND d.slug=e.division "
            "WHERE e.project=? AND e.belnap='T' ORDER BY e.updated_at DESC LIMIT 200",
            (project,),
        )
        t4_groups = {}  # (div, eval_fam, cohort, har_k, base_unit, metric_dir, shortlist_id, full_menu_id) -> list[rec]
        for e in t4_rows:
            if not _has_receipt(e):
                continue
            sec = _json_loads(e.get("secondary_json"), {})
            if not isinstance(sec, dict):
                continue
            if _parse_opt_bool(sec.get("full_scoped_comparison")) is not True:
                continue
            ev_fam = str(sec.get("evaluation_family") or "").strip()
            cohort = str(sec.get("dataset_cohort") or "").strip()
            har_k = str(sec.get("harness_key") or "").strip()
            m_unit_raw = str(sec.get("metric_unit") or "").strip()
            sl_id = str(sec.get("shortlist_id") or "").strip()
            fm_id = str(sec.get("full_menu_id") or "").strip()
            if not (ev_fam and cohort and har_k and m_unit_raw and sl_id and fm_id):
                continue
            # Guard 4: Require explicit optimization direction (metric_direction or embedded in metric_unit) and match division direction.
            base_unit, m_dir = _parse_metric_unit_and_direction(m_unit_raw, sec.get("metric_direction"))
            if not base_unit or not m_dir:
                continue
            div_dir = str(e.get("div_direction") or "").strip().lower()
            if div_dir in ("min", "max") and div_dir != m_dir:
                continue
            sc_ord = _parse_opt_float(sec.get("scale_order"))
            if sc_ord is None:
                continue
            sc_lbl = " ".join(str(sec.get("scale_key") or f"{sc_ord:g}").split()).strip()[:64]
            # Required explicit gross/total & excluded-choice costs (finite number OR explicit 'unknown' — NEVER infer!)
            g_tot_raw = sec["gross_total_cost"] if "gross_total_cost" in sec else sec.get("total_cost")
            g_exc_raw = sec["gross_excluded_choice_cost"] if "gross_excluded_choice_cost" in sec else sec.get("excluded_choice_cost")
            gt_k, gt_v = _parse_explicit_cost(g_tot_raw)
            ge_k, ge_v = _parse_explicit_cost(g_exc_raw)
            if gt_k is None or ge_k is None:
                continue
            # Optional paid costs: if supplied, must be valid number or 'unknown'; if omitted, explicitly tracked as unknown
            if "paid_total_cost" in sec:
                pt_k, pt_v = _parse_explicit_cost(sec.get("paid_total_cost"))
                if pt_k is None:
                    continue
            else:
                pt_k, pt_v = "unknown", "unknown"
            if "paid_excluded_choice_cost" in sec:
                pe_k, pe_v = _parse_explicit_cost(sec.get("paid_excluded_choice_cost"))
                if pe_k is None:
                    continue
            else:
                pe_k, pe_v = "unknown", "unknown"
            # Guard 3: Reject incompatible cost_unit mismatched against metric_unit base unit.
            raw_c_unit = str(sec.get("cost_unit") or "").strip()[:40]
            if raw_c_unit:
                cm = _METRIC_UNIT_DIR_RX.match(raw_c_unit)
                c_base = cm.group("base").strip() if cm else raw_c_unit
                if c_base.lower() != base_unit.lower():
                    continue
                c_unit = c_base
            else:
                c_unit = base_unit
            sl_miss = _parse_opt_nonneg_int(sec.get("shortlist_misses"))
            lost_n = _parse_opt_nonneg_int(sec.get("strictly_lost_decisions"))
            # Guard 1: Reject contradictory same-entry fields (shortlist_misses==0 with strictly_lost_decisions>0, or lost > misses).
            if sl_miss == 0 and lost_n is not None and lost_n > 0:
                continue
            if sl_miss is not None and lost_n is not None and lost_n > sl_miss:
                continue
            wit_ref = " ".join(str(sec.get("witness_ref") or "").split()).strip()[:120]
            rcpt_id = str(sec.get("receipt_id") or "").strip()[:120]
            gkey = (e["division"], ev_fam.lower(), cohort.lower(), har_k.lower(), base_unit.lower(), m_dir, sl_id.lower(), fm_id.lower())
            t4_groups.setdefault(gkey, []).append({
                "entry": e,
                "eval_fam": ev_fam, "cohort": cohort, "har_k": har_k,
                "m_unit": base_unit, "m_dir": m_dir, "sl_id": sl_id, "fm_id": fm_id,
                "scale_order": sc_ord, "scale_key": sc_lbl, "receipt_id": rcpt_id,
                "shortlist_misses": sl_miss, "strictly_lost_decisions": lost_n, "witness_ref": wit_ref,
                "gt": (gt_k, gt_v), "ge": (ge_k, ge_v), "pt": (pt_k, pt_v), "pe": (pe_k, pe_v),
                "cost_unit": c_unit,
            })

        best_t4 = None
        for gkey, recs in t4_groups.items():
            if len(recs) < 2:
                continue
            small_cands = [
                r for r in recs
                if r["shortlist_misses"] == 0 and (r["strictly_lost_decisions"] is None or r["strictly_lost_decisions"] == 0)
            ]
            large_cands = [
                r for r in recs
                if (r["strictly_lost_decisions"] is not None and r["strictly_lost_decisions"] > 0 and r["witness_ref"])
            ]
            for sm in small_cands:
                for lg in large_cands:
                    # Guard 2: Reject duplicate entry / receipt_id / receipt_sha256 / receipt_path / job_id / attest_id across pair.
                    if _same_receipt_identity(sm, lg):
                        continue
                    if not (sm["scale_order"] < lg["scale_order"]):
                        continue
                    # Require at least one receipt in the matched pair to be fresh within max_age_hours
                    if max(sm["entry"]["updated_at"], lg["entry"]["updated_at"]) < cutoff:
                        continue
                    dk = hashlib.sha256(
                        f"native-shortlist-scale-miss:{project}:{gkey[0]}:{gkey[1]}:{gkey[2]}:{gkey[3]}:{gkey[4]}:{gkey[5]}:{gkey[6]}:{gkey[7]}:{sm['scale_order']:g}->{lg['scale_order']:g}:{lg['witness_ref']}".encode("utf-8")
                    ).hexdigest()[:24]
                    if _advisory_suppressed_by_existing(store, project, dk, now_ep):
                        continue
                    rank = (lg["entry"]["updated_at"], lg["strictly_lost_decisions"], lg["scale_order"] - sm["scale_order"])
                    if best_t4 is None or rank > best_t4[0]:
                        best_t4 = (rank, sm, lg, dk)

        if best_t4 is not None:
            _rk, sm, lg, dk = best_t4
            se, le = sm["entry"], lg["entry"]
            c_u = lg["cost_unit"] or lg["m_unit"]
            m_dir = lg["m_dir"]
            gt_s = _fmt_cost_val(lg["gt"][0], lg["gt"][1], c_u)
            ge_s = _fmt_cost_val(lg["ge"][0], lg["ge"][1], c_u)
            pt_s = _fmt_cost_val(lg["pt"][0], lg["pt"][1], c_u)
            pe_s = _fmt_cost_val(lg["pe"][0], lg["pe"][1], c_u)
            unknown_fields = []
            if lg["gt"][0] == "unknown":
                unknown_fields.append("gross_total_cost")
            if lg["ge"][0] == "unknown":
                unknown_fields.append("gross_excluded_choice_cost")
            if lg["pt"][0] == "unknown":
                unknown_fields.append("paid_total_cost")
            if lg["pe"][0] == "unknown":
                unknown_fields.append("paid_excluded_choice_cost")
            unk_s = (", ".join(unknown_fields) if unknown_fields else "none")
            cost_line = f"gross(total={gt_s}, excluded={ge_s}) | paid(total={pt_s}, excluded={pe_s}) | unknown=[{unk_s}]"
            sm_rcpt = se.get("attest_id") or se.get("job_id") or (se.get("receipt_sha256") or "")[:10] or "receipt"
            lg_rcpt = le.get("attest_id") or le.get("job_id") or (le.get("receipt_sha256") or "")[:10] or "receipt"
            le_sec = _json_loads(le.get("secondary_json"), {})
            if not isinstance(le_sec, dict):
                le_sec = {}
            t4_item = {
                "division": le["division"],
                "category": "plausible_missed_gold",
                "family": lg["eval_fam"],
                "title": (
                    f"Shortlist {lg['sl_id']} held at scale {sm['scale_key']} (0 misses) "
                    f"but lost {lg['strictly_lost_decisions']} decision(s) at {lg['scale_key']} vs {lg['fm_id']}"
                ),
                "tuple_chain": [
                    f"shortlist:{lg['sl_id']}<-menu:{lg['fm_id']}",
                    f"scale:{sm['scale_key']}(0_miss)->{lg['scale_key']}({lg['strictly_lost_decisions']}_lost)",
                    f"witness:{lg['witness_ref']}",
                    "review_shortlist_coverage",
                ],
                "rationale": (
                    f"Matched full-scoped receipts ({lg['eval_fam']}/{lg['cohort']}/{lg['har_k']}, unit={lg['m_unit']}:{m_dir}) "
                    f"show shortlist {lg['sl_id']} had 0 misses at scale {sm['scale_key']} (ties=coverage) but suffered "
                    f"{lg['strictly_lost_decisions']} strictly lost decision(s) at larger scale {lg['scale_key']} "
                    f"against full menu {lg['fm_id']} (witness={lg['witness_ref']}). "
                    f"Explicit cost split (no inferred numbers): {cost_line}."
                ),
                "traces": [
                    {"id": se["id"], "label": f"scale={sm['scale_key']} (ord={sm['scale_order']:g}) shortlist_misses=0 ({sm_rcpt})"},
                    {"id": le["id"], "label": f"scale={lg['scale_key']} (ord={lg['scale_order']:g}) strictly_lost={lg['strictly_lost_decisions']} ({lg_rcpt})"},
                    {"id": lg["witness_ref"], "label": f"explicit witness for {lg['strictly_lost_decisions']} lost decision(s) at {lg['scale_key']}"},
                    {"id": "native-shortlist-scale-miss-v1", "label": f"{lg['eval_fam']}/{lg['cohort']}/{lg['har_k']} unit={lg['m_unit']}:{m_dir} shortlist={lg['sl_id']} menu={lg['fm_id']}"},
                ],
                "priority": 30,
                "rule_id": "native-shortlist-scale-miss-v1",
                "verification_scope": "priced_promotion",
                "price": cost_line[:180],
                "unresolved_decision": f"Review whether shortlist {lg['sl_id']} needs expansion against {lg['fm_id']} at scale {lg['scale_key']}+",
                "missing_witness": f"Cost-accounted decision on whether witness {lg['witness_ref']} justifies expanding {lg['sl_id']} (unknown={unk_s})",
                "outcome_branches": [
                    {"outcome": "Paid excluded-choice loss justifies menu expansion", "next_action": "Review candidate choice(s) from witness for next shortlist revision"},
                    {"outcome": "Paid cost outweighs excluded-choice gain or remains unverified", "next_action": "Defer expansion and retain current shortlist with documented witness"},
                ],
                "coverage_action": "new_probe",
                "next_check": f"Inspect witness {lg['witness_ref']} and reconcile gross vs paid vs unknown cost ({unk_s}) before revising {lg['sl_id']}",
                "stop_if": "Shortlist revised or excluded-choice cost confirmed below threshold",
                "candidate_entry_id": le["id"],
                "witness_ref": lg["witness_ref"],
                "high_impact": True,
                "consequence": (
                    f"Shortlist {lg['sl_id']} may drop {lg['strictly_lost_decisions']} decision(s) at scale {lg['scale_key']} "
                    f"vs {lg['fm_id']} if left unreviewed"
                ),
                "telemetry_notes": {
                    "cost_breakdown": {
                        "unit": c_u,
                        "metric_direction": m_dir,
                        "smaller_scale": {
                            "scale": sm["scale_key"], "gross_total": sm["gt"][1], "gross_excluded": sm["ge"][1],
                            "paid_total": sm["pt"][1], "paid_excluded": sm["pe"][1],
                        },
                        "larger_scale": {
                            "scale": lg["scale_key"], "gross_total": lg["gt"][1], "gross_excluded": lg["ge"][1],
                            "paid_total": lg["pt"][1], "paid_excluded": lg["pe"][1],
                        },
                        "unknown_fields": unknown_fields,
                    }
                },
                "dedupe_key": dk,
            }
            for ek in ("paid_improvement", "net_paid_improvement", "index_overhead_net", "overhead_net", "materiality_floor"):
                ev = _parse_opt_float(le_sec.get(ek))
                if ev is not None:
                    t4_item[ek] = ev
            candidates.append(t4_item)
            slots_left -= 1

    emitted = []
    if candidates and not dry_run:
        res = push_advisories(
            store, project,
            {"advisories": candidates[:ADVISORY_MAX_SURFACED], "batch_id": f"native-{now()[:16]}", "source": "league.tick"},
            actor="system",
        )
        emitted = res.get("advisories") or []
    return {
        "project": project,
        "dry_run": bool(dry_run),
        "slots_left": slots_left,
        "candidates": candidates,
        "emitted": emitted,
        "skipped_reason": "" if candidates else "no_matching_triggers",
        "side_effects": dict(ADVISORY_NO_SIDE_EFFECTS),
    }


# ---------- #1801 Scoped Owner-Only Attention Escalation ("Tattle" Ping) ----------

_NON_BACKING_ID_PREFIXES = ("native-", "rule-", "rule:", "policy-")


def _tattle_config_summary(cfg):
    return {
        "policy_origin": "helper_proposed_defaults_unless_overridden",
        "fixed_owner_thresholds": False,
        "tattle_enabled": bool(cfg.get("tattle_enabled")),
        "tattle_decision_reversal_enabled": bool(cfg.get("tattle_decision_reversal_enabled")),
        "tattle_value_info_lo": (float(cfg["tattle_value_info_lo"]) if cfg.get("tattle_value_info_lo") is not None else None),
        "tattle_value_info_hi": (float(cfg["tattle_value_info_hi"]) if cfg.get("tattle_value_info_hi") is not None else None),
        "tattle_value_info_unit": (cfg.get("tattle_value_info_unit") or ""),
        "tattle_grace_minutes": float(cfg.get("tattle_grace_minutes") if cfg.get("tattle_grace_minutes") is not None else TATTLE_HELPER_DEFAULTS["tattle_grace_minutes"]),
        "tattle_include_stale_accepted": bool(cfg.get("tattle_include_stale_accepted")),
        "tattle_stale_accepted_minutes": float(cfg.get("tattle_stale_accepted_minutes") if cfg.get("tattle_stale_accepted_minutes") is not None else TATTLE_HELPER_DEFAULTS["tattle_stale_accepted_minutes"]),
        "tattle_cooldown_minutes": float(cfg.get("tattle_cooldown_minutes") if cfg.get("tattle_cooldown_minutes") is not None else TATTLE_HELPER_DEFAULTS["tattle_cooldown_minutes"]),
        "tattle_max_active": int(cfg.get("tattle_max_active") if cfg.get("tattle_max_active") is not None else TATTLE_HELPER_DEFAULTS["tattle_max_active"]),
        "tattle_min_confidence": float(cfg.get("tattle_min_confidence") if cfg.get("tattle_min_confidence") is not None else TATTLE_HELPER_DEFAULTS["tattle_min_confidence"]),
        "tattle_materiality_floor": float(cfg.get("tattle_materiality_floor") if cfg.get("tattle_materiality_floor") is not None else TATTLE_HELPER_DEFAULTS["tattle_materiality_floor"]),
        "tattle_source_max_age_hours": float(TATTLE_HELPER_DEFAULTS["tattle_source_max_age_hours"]),
        "tattle_defer_cooldown_hours": float(TATTLE_HELPER_DEFAULTS["tattle_defer_cooldown_hours"]),
    }


def _tattle_view(row):
    cue = _json_loads(row.get("cue_json"), {})
    return {
        "schema": TATTLE_SCHEMA,
        "id": row["id"],
        "project": row["project"],
        "division": row["division"],
        "trigger_kind": row["trigger_kind"],
        "fingerprint": row["fingerprint"],
        "advisory_id": row.get("advisory_id") or "",
        "target_id": row.get("target_id") or "",
        "witness_ref": row.get("witness_ref") or "",
        "title": row["title"],
        "summary": row["summary"],
        "consequence": row.get("consequence") or "",
        "cost_summary": _json_loads(row.get("cost_summary_json"), {}),
        "evidence": _json_loads(row.get("evidence_json"), []),
        "cue": cue if isinstance(cue, dict) else {},
        "review_only": True,
        "permission_to_act": False,
        "decision_id": row.get("decision_id") or "",
        "status": row["status"],
        "owner_choice": row.get("owner_choice") or "",
        "owner_note": row.get("owner_note") or "",
        "decided_by": row.get("decided_by") or "",
        "decided_at": row.get("decided_at") or "",
        "cooldown_until": row.get("cooldown_until") or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "choices": list(TATTLE_OWNER_CHOICES),
        "boundaries": dict(TATTLE_BOUNDARIES),
    }


def _extract_tattle_evidence(traces, extra=()):
    """Normalize structured evidence links (capped to 5) and count distinct non-rule backing IDs."""
    links = []
    seen_ids = set()
    backing_ids = set()
    for raw in list(traces or ()) + list(extra or ()):
        if isinstance(raw, dict):
            tid = " ".join(str(raw.get("id") or raw.get("ref") or "").split()).strip()[:100]
            lbl = " ".join(str(raw.get("label") or raw.get("summary") or "").split()).strip()[:160]
        else:
            tid = " ".join(str(raw or "").split()).strip()[:100]
            lbl = ""
        if not tid:
            continue
        lk = tid.lower()
        if lk in seen_ids:
            continue
        seen_ids.add(lk)
        links.append({"id": tid, "label": lbl or tid})
        if not any(lk.startswith(p) for p in _NON_BACKING_ID_PREFIXES):
            backing_ids.add(lk)
        if len(links) >= 5:
            break
    return links, len(backing_ids)


def _extract_tattle_cost_summary(adv_row=None, dm=None, entry_row=None):
    """Extract explicit structured gross / paid / unknown cost split without ever inferring missing numbers."""
    dm = dm if isinstance(dm, dict) else {}
    tel = dm.get("telemetry_notes") if isinstance(dm.get("telemetry_notes"), dict) else {}
    cb = tel.get("cost_breakdown") if isinstance(tel.get("cost_breakdown"), dict) else None
    if cb:
        unit = str(cb.get("unit") or "").strip()
        lg = cb.get("larger_scale") if isinstance(cb.get("larger_scale"), dict) else {}
        unk = list(cb.get("unknown_fields") or [])
        gross_tot = lg.get("gross_total", "unknown")
        gross_exc = lg.get("gross_excluded", "unknown")
        paid_tot = lg.get("paid_total", "unknown")
        paid_exc = lg.get("paid_excluded", "unknown")
        cs = {
            "unit": unit,
            "gross": {"total": gross_tot, "excluded": gross_exc},
            "paid": {"total": paid_tot, "excluded": paid_exc},
            "unknown_fields": unk,
            "inferred": False,
        }
        u_sfx = f" {unit}" if unit else ""
        gt_s = f"{gross_tot:g}{u_sfx}" if isinstance(gross_tot, (int, float)) else str(gross_tot)
        ge_s = f"{gross_exc:g}{u_sfx}" if isinstance(gross_exc, (int, float)) else str(gross_exc)
        pt_s = f"{paid_tot:g}{u_sfx}" if isinstance(paid_tot, (int, float)) else str(paid_tot)
        pe_s = f"{paid_exc:g}{u_sfx}" if isinstance(paid_exc, (int, float)) else str(paid_exc)
        line = f"gross(total={gt_s}, excluded={ge_s}) | paid(total={pt_s}, excluded={pe_s}) | unknown=[{', '.join(unk) or 'none'}]"
        return cs, line

    cs_raw = dm.get("cost_summary") if isinstance(dm.get("cost_summary"), dict) else None
    if cs_raw:
        gross = cs_raw.get("gross", "unknown")
        paid = cs_raw.get("paid", "unknown")
        unk = list(cs_raw.get("unknown") or cs_raw.get("unknown_fields") or [])
        if gross == "unknown" and "gross" not in unk:
            unk.append("gross")
        if paid == "unknown" and "paid" not in unk:
            unk.append("paid")
        unit = str(cs_raw.get("unit") or "").strip()
        cs = {"unit": unit, "gross": gross, "paid": paid, "unknown_fields": unk, "inferred": False}
        for nk in ("paid_improvement", "net_paid_improvement", "paid_net_improvement", "net_paid_delta",
                   "index_overhead_net", "overhead_net", "net_after_overhead", "index_net", "materiality_floor"):
            if nk in cs_raw:
                nv = _parse_opt_float(cs_raw.get(nk))
                if nv is not None:
                    cs[nk] = nv
        line = f"gross={gross} | paid={paid} | unknown=[{', '.join(str(x) for x in unk) or 'none'}]"
        return cs, line

    if entry_row:
        sec = _json_loads(entry_row.get("secondary_json"), {})
        if not isinstance(sec, dict):
            sec = {}
        gt_k, gt_v = _parse_explicit_cost(sec.get("gross_total_cost", sec.get("raw_delta")))
        pt_k, pt_v = _parse_explicit_cost(sec.get("paid_total_cost", sec.get("priced_delta")))
        unk = []
        if gt_k != "number":
            gt_v = "unknown"
            unk.append("gross_cost")
        if pt_k != "number":
            pt_v = "unknown"
            unk.append("paid_cost")
        cs = {"unit": str(sec.get("metric_unit") or "").strip(), "gross": gt_v, "paid": pt_v, "unknown_fields": unk, "inferred": False}
        line = f"gross={gt_v} | paid={pt_v} | unknown=[{', '.join(unk) or 'none'}]"
        return cs, line

    pnote = (adv_row.get("price_note") or "").strip() if adv_row else ""
    cs = {
        "unit": "",
        "gross": pnote or "unknown",
        "paid": "unknown",
        "unknown_fields": ["paid_cost"] if pnote else ["gross_cost", "paid_cost"],
        "inferred": False,
    }
    line = (
        f"gross_note={pnote[:100]} | paid=unknown | unknown=[paid_cost]"
        if pnote else "gross=unknown | paid=unknown | unknown=[gross_cost, paid_cost]"
    )
    return cs, line


def _is_active_contradiction_target(store, project, division, target_id, *, self_advisory_id=""):
    """Verify `target_id` resolves to a currently ACTIVE decision on `project` (champ, active pocket, or accepted advisory)."""
    tid = str(target_id or "").strip()
    if not tid:
        return None
    if division and division != "*":
        div = store.one(
            "SELECT slug, trusted_champion_id FROM league_divisions WHERE project=? AND slug=? AND trusted_champion_id=?",
            (project, division, tid),
        )
    else:
        div = store.one(
            "SELECT slug, trusted_champion_id FROM league_divisions WHERE project=? AND trusted_champion_id=?",
            (project, tid),
        )
    if div:
        return ("trusted_champion", div["slug"], tid)
    pkt = store.one(
        "SELECT id, division, status FROM league_pockets WHERE project=? AND (id=? OR name=?) "
        "AND status IN ('ACTIVE','UNPORTED_CARRYOVER') LIMIT 1",
        (project, tid, tid),
    )
    if pkt:
        return ("active_pocket", pkt["division"], pkt["id"])
    adv = store.one(
        "SELECT id, division, status FROM league_advisories WHERE project=? AND (id=? OR external_id=?) "
        "AND status='ACCEPTED_FOR_REVIEW' LIMIT 1",
        (project, tid, tid),
    )
    if adv and adv["id"] != self_advisory_id:
        return ("accepted_advisory", adv["division"], adv["id"])
    return None


def _has_structured_followthrough(store, project, adv_row, decision_at):
    """Deterministically check structured DB state (ZERO prose parsing!) for real follow-through after `decision_at`."""
    if not decision_at:
        return False, ""
    div = adv_row.get("division") or "*"
    dm = _json_loads(adv_row.get("decision_meta_json"), {})
    if not isinstance(dm, dict):
        dm = {}
    wjid = str(dm.get("watched_job_id") or "").strip()
    if wjid:
        j = store.one("SELECT id, state, finished_at FROM jobs WHERE project=? AND id=?", (project, wjid))
        if j:
            if j["state"] in ("queued", "running", "starting"):
                return True, f"watched_job_active:{wjid}"
            if (j.get("finished_at") or "") > decision_at and is_job_logged(store, project, wjid):
                return True, f"watched_job_logged:{wjid}"

    if div != "*":
        r = store.one(
            "SELECT id FROM league_entries WHERE project=? AND division=? AND updated_at > ? LIMIT 1",
            (project, div, decision_at),
        )
    else:
        r = store.one("SELECT id FROM league_entries WHERE project=? AND updated_at > ? LIMIT 1", (project, decision_at))
    if r:
        return True, f"league_entry_updated:{r['id']}"

    if div != "*":
        r = store.one(
            "SELECT id FROM league_pockets WHERE project=? AND division=? AND updated_at > ? LIMIT 1",
            (project, div, decision_at),
        )
    else:
        r = store.one("SELECT id FROM league_pockets WHERE project=? AND updated_at > ? LIMIT 1", (project, decision_at))
    if r:
        return True, f"league_pocket_updated:{r['id']}"

    if div != "*":
        r = store.one(
            "SELECT id FROM league_nogoods WHERE project=? AND division IN ('*', ?) AND created_at > ? LIMIT 1",
            (project, div, decision_at),
        )
    else:
        r = store.one("SELECT id FROM league_nogoods WHERE project=? AND created_at > ? LIMIT 1", (project, decision_at))
    if r:
        return True, f"league_nogood_logged:{r['id']}"

    if div != "*":
        r = store.one(
            "SELECT id FROM league_poker_watches WHERE project=? AND division=? AND created_at > ? LIMIT 1",
            (project, div, decision_at),
        )
    else:
        r = store.one("SELECT id FROM league_poker_watches WHERE project=? AND created_at > ? LIMIT 1", (project, decision_at))
    if r:
        return True, f"poker_watch_added:{r['id']}"

    try:
        if div != "*":
            r = store.one(
                "SELECT id FROM chain_tasks WHERE project=? AND division=? AND (created_at > ? OR updated_at > ?) LIMIT 1",
                (project, div, decision_at, decision_at),
            )
            if r:
                return True, f"chain_task_activity:{r['id']}"
        else:
            r = store.one(
                "SELECT id FROM jobs WHERE project=? AND created_at > ? LIMIT 1",
                (project, decision_at),
            )
            if r:
                return True, f"job_started:{r['id']}"
    except Exception:
        pass
    return False, ""


def _entry_identity_tokens(entry_row):
    """Canonical identity token set for one league entry (entry id, receipt_id, sha256, realpath, job_id, attest_id)."""
    toks = set()
    if entry_row.get("id"):
        toks.add(f"entry:{str(entry_row['id']).strip().lower()}")
    sec = _json_loads(entry_row.get("secondary_json"), {})
    if isinstance(sec, dict) and sec.get("receipt_id"):
        toks.add(f"rcpt:{str(sec['receipt_id']).strip().lower()}")
    if entry_row.get("receipt_sha256"):
        toks.add(f"sha:{str(entry_row['receipt_sha256']).strip().lower()}")
    if entry_row.get("receipt_path"):
        toks.add(f"path:{os.path.realpath(str(entry_row['receipt_path']).strip())}")
    if entry_row.get("job_id"):
        toks.add(f"job:{str(entry_row['job_id']).strip().lower()}")
    if entry_row.get("attest_id"):
        toks.add(f"att:{str(entry_row['attest_id']).strip().lower()}")
    return toks


def _resolve_distinct_t_receipts(store, project, ref_ids):
    """Resolve referenced IDs to alias-collapsed distinct verified `belnap='T'` receipt entries (FA-2).

    Prevents receipt-vs-attestation/job/sha/path alias double-counting and fails closed if any referenced
    league entry is non-`T` (`U`/`B`/`F`) — never reclassifies `U` to `T`.
    Returns `(distinct_t_entries, non_t_entries, canonical_identity_keys)`.
    """
    clean_ids = [str(x or "").strip() for x in (ref_ids or ()) if str(x or "").strip()]
    if not clean_ids:
        return [], [], []
    all_entries = store.q("SELECT * FROM league_entries WHERE project=?", (project,))
    by_lookup = {}
    for e in all_entries:
        sec = _json_loads(e.get("secondary_json"), {})
        rcpt_id = str(sec.get("receipt_id") or "").strip().lower() if isinstance(sec, dict) else ""
        keys = [
            e["id"].lower(),
            (e.get("job_id") or "").strip().lower(),
            (e.get("attest_id") or "").strip().lower(),
            (e.get("receipt_sha256") or "").strip().lower(),
            rcpt_id,
        ]
        if e.get("receipt_sha256"):
            keys.append(f"sha:{e['receipt_sha256'][:12].lower()}")
        if e.get("receipt_path"):
            keys.append(os.path.realpath(e["receipt_path"]).lower())
        for k in keys:
            if k:
                by_lookup.setdefault(k, []).append(e)

    matched = {}
    for rid in clean_ids:
        rl = rid.lower()
        for e in by_lookup.get(rl, ()):
            matched[e["id"]] = e
        if "/" in rid:
            rp = os.path.realpath(rid).lower()
            for e in by_lookup.get(rp, ()):
                matched[e["id"]] = e

    non_t = []
    t_raw = []
    for e in matched.values():
        if e.get("belnap") != "T":
            non_t.append(e)
        elif _has_receipt(e):
            t_raw.append(e)

    # Collapse aliases: two [T] entries sharing ANY token (id/receipt_id/sha256/realpath/job_id/attest_id) count as ONE!
    clusters = []  # list of (token_set, representative_entry)
    for e in sorted(t_raw, key=lambda r: (r.get("created_at") or "", r["id"])):
        etoks = _entry_identity_tokens(e)
        merged = None
        for idx, (ctoks, _rep) in enumerate(clusters):
            if etoks & ctoks:
                ctoks.update(etoks)
                merged = idx
                break
        if merged is None:
            clusters.append((set(etoks), e))

    distinct_t = [rep for _toks, rep in clusters]
    canon_keys = sorted(min(toks) for toks, _rep in clusters if toks)
    return distinct_t, non_t, canon_keys


def _numeric_cost_check(cost_summary):
    """True iff `cost_summary` declares finite numeric gross & paid costs with ZERO unknown fields (FA-2)."""
    if not isinstance(cost_summary, dict):
        return False, "fa2_missing_cost_summary"
    if cost_summary.get("unknown_fields"):
        return False, f"fa2_unknown_cost_fields({','.join(str(x) for x in cost_summary['unknown_fields'][:4])})"

    def _val_is_numeric(v):
        if isinstance(v, bool):
            return False
        if isinstance(v, (int, float)):
            return math.isfinite(float(v))
        if isinstance(v, dict):
            if not v:
                return False
            return all(_val_is_numeric(sv) for sv in v.values())
        return False

    if not _val_is_numeric(cost_summary.get("gross")):
        return False, "fa2_non_numeric_gross_cost"
    if not _val_is_numeric(cost_summary.get("paid")):
        return False, "fa2_non_numeric_paid_cost"
    return True, ""


def _extract_numeric_net_metrics(cost_summary, dm=None, entry_row=None):
    """Return `(paid_improvement, index_overhead_net, item_materiality_floor)` from explicit numeric fields only."""
    dm = dm if isinstance(dm, dict) else {}
    cs = cost_summary if isinstance(cost_summary, dict) else {}
    sec = _json_loads(entry_row.get("secondary_json"), {}) if entry_row else {}
    if not isinstance(sec, dict):
        sec = {}

    def _first_num(*keys):
        for src in (cs, dm, sec):
            for k in keys:
                if k in src:
                    v = _parse_opt_float(src.get(k))
                    if v is not None:
                        return v
        return None

    paid_imp = _first_num("paid_improvement", "net_paid_improvement", "paid_net_improvement", "net_paid_delta")
    idx_net = _first_num("index_overhead_net", "overhead_net", "net_after_overhead", "index_net")
    item_fl = _first_num("materiality_floor")
    return paid_imp, idx_net, item_fl


def _verify_tattle_fa1_to_fa4(
    store, project, division, *,
    trigger_kind, ref_ids, candidate_entry_id, target_id,
    cost_summary, dm, entry_row, materiality_floor,
):
    """Enforce fail-closed FA-1..FA-4 guards (numeric paid & overhead net > 0, >=2 distinct [T] receipt identities,
    materiality floor, and strictly beating active global division incumbent).
    Returns `(ok, reason, distinct_t_entries, canon_identity_keys, metrics_dict)`.
    """
    dm = dm if isinstance(dm, dict) else {}
    # FA-2 (part 1): Alias-collapsed distinct verified belnap='T' receipts; fail closed on any [U]/[B]/[F] entry!
    distinct_t, non_t, canon_keys = _resolve_distinct_t_receipts(store, project, ref_ids)
    if non_t:
        bad = ",".join(f"{e['id']}[{e['belnap']}]" for e in non_t[:3])
        return False, f"fa2_non_T_backing_entry({bad})", distinct_t, canon_keys, {}
    if len(distinct_t) < 2:
        return False, f"fa2_need_2_distinct_T_receipts(got={len(distinct_t)})", distinct_t, canon_keys, {}

    # FA-2 (part 2) + FA-1 + FA-3: Monetary/priced upside OR explicit non-monetary corroborated foundational upside
    is_foundational = (
        dm.get("non_monetary_division") is True
        and dm.get("foundational_upside") is True
        and dm.get("corroborated") is True
    )
    paid_imp, idx_net, item_fl = _extract_numeric_net_metrics(cost_summary, dm=dm, entry_row=entry_row)
    eff_floor = max(float(materiality_floor), float(item_fl) if (item_fl is not None and item_fl > 0.0) else 0.0)
    if is_foundational:
        f_delta = _parse_opt_float(dm.get("foundational_delta"))
        if f_delta is None or f_delta <= 0.0:
            return False, f"fa1_foundational_delta_not_positive(got={f_delta})", distinct_t, canon_keys, {}
        if not (eff_floor > 0.0 and f_delta > eff_floor):
            return False, f"fa3_foundational_below_materiality_floor({f_delta:g}<={eff_floor:g})", distinct_t, canon_keys, {}
        fa_paid_val = f_delta
        fa_idx_val = f_delta
    else:
        ok_cost, cost_rsn = _numeric_cost_check(cost_summary)
        if not ok_cost:
            return False, cost_rsn, distinct_t, canon_keys, {}
        if paid_imp is None or paid_imp <= 0.0:
            return False, f"fa1_paid_improvement_not_positive(got={paid_imp})", distinct_t, canon_keys, {}
        if idx_net is None or idx_net <= 0.0:
            return False, f"fa1_index_overhead_net_not_positive(got={idx_net})", distinct_t, canon_keys, {}
        if not (eff_floor > 0.0 and paid_imp > eff_floor):
            return False, f"fa3_below_materiality_floor({paid_imp:g}<={eff_floor:g})", distinct_t, canon_keys, {}
        fa_paid_val = paid_imp
        fa_idx_val = idx_net

    # FA-4: Candidate strictly beats active global division incumbent (block local sub-comparison wins trailing global champ)
    div_row = None
    if division and division != "*":
        div_row = store.one(
            "SELECT slug, direction, trusted_champion_id FROM league_divisions WHERE project=? AND slug=?",
            (project, division),
        )
    if div_row and div_row.get("trusted_champion_id"):
        champ_id = div_row["trusted_champion_id"]
        champ = store.one("SELECT * FROM league_entries WHERE id=? AND project=?", (champ_id, project))
        if champ and champ.get("primary_value") is not None:
            champ_val = float(champ["primary_value"])
            direction = (div_row.get("direction") or "min").strip().lower()
            if trigger_kind != "verified_material_contradiction":
                cand_entry = None
                if candidate_entry_id:
                    for e in distinct_t:
                        if e["id"] == candidate_entry_id and e["division"] == division:
                            cand_entry = e
                            break
                    if cand_entry is None:
                        return False, f"fa4_candidate_entry_not_verified_T({candidate_entry_id})", distinct_t, canon_keys, {}
                else:
                    div_cands = [
                        e for e in distinct_t
                        if e["division"] == division and e["id"] != champ_id and e.get("primary_value") is not None
                    ]
                    if div_cands:
                        cand_entry = (
                            min(div_cands, key=lambda r: float(r["primary_value"]))
                            if direction == "min"
                            else max(div_cands, key=lambda r: float(r["primary_value"]))
                        )
                if cand_entry is None or cand_entry.get("primary_value") is None:
                    return False, "fa4_no_verified_candidate_vs_global_incumbent", distinct_t, canon_keys, {}
                if cand_entry["id"] == champ_id:
                    return False, "fa4_candidate_is_already_global_incumbent", distinct_t, canon_keys, {}
                cand_val = float(cand_entry["primary_value"])
                if direction == "min" and not (cand_val < champ_val):
                    return False, f"fa4_trails_global_incumbent({cand_val:g}>={champ_val:g})", distinct_t, canon_keys, {}
                if direction == "max" and not (cand_val > champ_val):
                    return False, f"fa4_trails_global_incumbent({cand_val:g}<={champ_val:g})", distinct_t, canon_keys, {}
                # Cross-check explicit candidate secondary priced_delta does not contradict improvement direction
                csec = _json_loads(cand_entry.get("secondary_json"), {})
                if isinstance(csec, dict):
                    cpd = _parse_opt_float(csec.get("priced_delta"))
                    if cpd is not None:
                        if (direction == "min" and cpd >= 0.0) or (direction == "max" and cpd <= 0.0):
                            return False, f"fa1_candidate_priced_delta_non_improving({cpd:g})", distinct_t, canon_keys, {}
            else:
                # For contradiction trigger: if a replacement candidate_entry_id is explicitly cited, ensure it also beats global incumbent
                if candidate_entry_id and candidate_entry_id != champ_id:
                    rep = next((e for e in distinct_t if e["id"] == candidate_entry_id), None)
                    if rep and rep.get("primary_value") is not None:
                        rv = float(rep["primary_value"])
                        if (direction == "min" and not (rv < champ_val)) or (direction == "max" and not (rv > champ_val)):
                            return False, f"fa4_contradiction_replacement_trails_incumbent({rv:g}_vs_{champ_val:g})", distinct_t, canon_keys, {}

    return True, "", distinct_t, canon_keys, {
        "paid_improvement": fa_paid_val,
        "index_overhead_net": fa_idx_val,
        "materiality_floor": eff_floor,
        "distinct_t_count": len(distinct_t),
        "foundational_upside": is_foundational,
    }


def _tattle_is_high_surprise_structured(adv_row, dm, min_conf, *, cost_summary=None, materiality_floor=1.0):
    """True ONLY on explicitly corroborated material upside (NEVER unconditional Trigger 3/4 rule_id, NEVER prose).

    Requires EITHER:
      - explicit numeric paid_improvement > materiality_floor AND index_overhead_net > 0, OR
      - explicitly tagged corroborated non-monetary foundational upside (`non_monetary_division=True`,
        `foundational_upside=True`, `corroborated=True`, numeric `foundational_delta > materiality_floor`),
    alongside structured impact metadata (`high_impact=True` or `confidence >= min_conf`).
    Team inactivity alone is NEVER evidence of high impact.
    """
    rule_id = (adv_row.get("rule_id") or "").strip()
    if rule_id in ("native-raw-win-rent-loss-scout-v1", "native-watch-existing-ref-v1", "native-priced-review-v1"):
        return False, f"fa1_blocked_raw_or_watch_rule:{rule_id}"
    is_foundational = (
        dm.get("non_monetary_division") is True
        and dm.get("foundational_upside") is True
        and dm.get("corroborated") is True
    )
    paid_imp, idx_net, item_fl = _extract_numeric_net_metrics(cost_summary or dm.get("cost_summary") or {}, dm=dm)
    eff_floor = max(float(materiality_floor), float(item_fl) if (item_fl is not None and item_fl > 0.0) else 0.0)
    if is_foundational:
        f_delta = _parse_opt_float(dm.get("foundational_delta"))
        if f_delta is None or f_delta <= eff_floor:
            return False, f"fa3_foundational_not_material(got={f_delta},floor={eff_floor:g})"
        upside_tag = f"corroborated_foundational_upside(+{f_delta:g})"
    else:
        if paid_imp is None or paid_imp <= 0.0 or idx_net is None or idx_net <= 0.0:
            return False, f"fa1_no_positive_paid_and_overhead_net(paid={paid_imp},idx={idx_net})"
        if not (eff_floor > 0.0 and paid_imp > eff_floor):
            return False, f"fa3_below_materiality_floor({paid_imp:g}<={eff_floor:g})"
        upside_tag = f"material_paid_upside(+{paid_imp:g},idx=+{idx_net:g})"

    conf = adv_row.get("confidence")
    conf_ok = (conf is not None and isinstance(conf, (int, float)) and float(conf) >= float(min_conf))
    if isinstance(dm.get("high_impact"), bool) and dm["high_impact"] and (conf_ok or rule_id == "native-shortlist-scale-miss-v1"):
        return True, f"{upside_tag};structured_high_impact"
    if conf_ok and adv_row.get("category") in ("plausible_missed_gold", "plausible_nogood") and (
        dm.get("missing_witness") or dm.get("unresolved_decision")
    ):
        return True, f"{upside_tag};structured_{adv_row['category']}(conf={float(conf):.2f})"
    return False, "not_structured_high_surprise"


def _reconcile_tattle_decisions(store, project, *, dry_run=False):
    """Return active/unacked owner tattle rows across restarts (checking both `decisions` and unacked `notifications`)."""
    rows = store.q("SELECT * FROM league_tattles WHERE project=? ORDER BY created_at ASC", (project,))
    unacked = []
    for r in rows:
        did = r.get("decision_id") or ""
        dec = store.decision(did) if did else None
        ntf = (
            store.one("SELECT id, acked_at FROM notifications WHERE idem=? LIMIT 1", (f"decision:{did}",))
            if did else None
        )
        if r["status"] == "OPEN":
            if dec and dec.get("state") != "open":
                if not dry_run:
                    ans = (dec.get("answer") or dec.get("state") or "dismissed").strip().lower()
                    resolve_tattle_by_decision(store, did, ans, by=dec.get("answered_by") or "owner")
                if ntf and ntf.get("acked_at") is None:
                    unacked.append(r)
                continue
            unacked.append(r)
        elif ntf and ntf.get("acked_at") is None:
            # Persisted unacked owner notification linked to this tattle still counts toward <=1 unacked cap!
            unacked.append(r)
    return unacked


def _tattle_suppressed_by_fingerprint(store, project, fp, now_ep):
    """Permanent content-addressed incident dedupe (FA-6): once emitted, the same fingerprint NEVER re-pings across restarts."""
    row = store.one(
        "SELECT id, status, owner_choice FROM league_tattles WHERE project=? AND fingerprint=? LIMIT 1",
        (project, fp),
    )
    if row:
        return f"fa6_permanent_dedupe:{row['status'].lower()}:{row['id']}"
    return ""


def _resolve_distinct_verified_receipts(store, project, ref_ids):
    """Resolve referenced IDs to alias-collapsed distinct verified host-receipted entries (`belnap IN ('T','F','B')`).

    Used by #1822 decision-reversal & both-choices-invalid cues ("where it fails, not just brine"):
    - Allows verified `[T]`, `[F]`, and `[B]` receipts with real host receipt backing (`_has_receipt`).
    - HARD FAILS CLOSED on any provisional `[U]` entry (never reclassifies `[U]` to `[T]`).
    - Collapses all receipt/attest/job/sha256/realpath aliases so duplicates NEVER double-count.
    Returns `(distinct_verified_entries, unverified_u_entries, canonical_identity_keys)`.
    """
    clean_ids = [str(x or "").strip() for x in (ref_ids or ()) if str(x or "").strip()]
    if not clean_ids:
        return [], [], []
    all_entries = store.q("SELECT * FROM league_entries WHERE project=?", (project,))
    by_lookup = {}
    for e in all_entries:
        sec = _json_loads(e.get("secondary_json"), {})
        rcpt_id = str(sec.get("receipt_id") or "").strip().lower() if isinstance(sec, dict) else ""
        keys = [
            e["id"].lower(),
            (e.get("job_id") or "").strip().lower(),
            (e.get("attest_id") or "").strip().lower(),
            (e.get("receipt_sha256") or "").strip().lower(),
            rcpt_id,
        ]
        if e.get("receipt_sha256"):
            keys.append(f"sha:{e['receipt_sha256'][:12].lower()}")
        if e.get("receipt_path"):
            keys.append(os.path.realpath(e["receipt_path"]).lower())
        for k in keys:
            if k:
                by_lookup.setdefault(k, []).append(e)

    matched = {}
    for rid in clean_ids:
        rl = rid.lower()
        for e in by_lookup.get(rl, ()):
            matched[e["id"]] = e
        if "/" in rid:
            rp = os.path.realpath(rid).lower()
            for e in by_lookup.get(rp, ()):
                matched[e["id"]] = e

    unverified_u = []
    v_raw = []
    for e in matched.values():
        if e.get("belnap") == "U":
            unverified_u.append(e)
        elif e.get("belnap") in ("T", "F", "B") and _has_receipt(e):
            v_raw.append(e)

    clusters = []
    for e in sorted(v_raw, key=lambda r: (r.get("created_at") or "", r["id"])):
        etoks = _entry_identity_tokens(e)
        merged = None
        for idx, (ctoks, _rep) in enumerate(clusters):
            if etoks & ctoks:
                ctoks.update(etoks)
                merged = idx
                break
        if merged is None:
            clusters.append((set(etoks), e))

    distinct_v = [rep for _toks, rep in clusters]
    canon_keys = sorted(min(toks) for toks, _rep in clusters if toks)
    return distinct_v, unverified_u, canon_keys


def _parse_opt_decimal(val):
    """Parse finite exact Decimal without IEEE-754 float drift at materiality boundaries; None if absent/invalid."""
    if val is None or isinstance(val, bool):
        return None
    try:
        if isinstance(val, Decimal):
            d = val
        elif isinstance(val, (int, float)):
            if not math.isfinite(float(val)):
                return None
            d = Decimal(str(val))
        elif isinstance(val, str):
            s = val.strip()
            if not s:
                return None
            d = Decimal(s)
        else:
            return None
        if not d.is_finite() or abs(d) > Decimal("1e300"):
            return None
        return d if math.isfinite(float(d)) else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _dec_str(d):
    """Compact human-readable exact decimal string (strips trailing zeros cleanly)."""
    if d is None:
        return "none"
    s = format(d.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _evaluate_decision_reversal_payload(
    store, project, division, dr, *,
    source_id, title_fallback, evidence_raw, tcfg, mat_floor, now_ep,
    src_created_ep, grace_min, max_src_age_s, lead_disp_fn, advisory_id="",
):
    """Deterministic #1822 evaluator for `decision_reversal_cue` and `both_choices_invalid_reframe`.

    Returns `(candidate_dict_or_None, suppress_reason_str)`.
    Strict fail-closed contract:
      - Separate explicit cue (NEVER bypasses #1801 verified-win rules).
      - Uses exact `decimal.Decimal` arithmetic at all materiality boundaries (zero IEEE-754 rounding false cues).
      - Edge case (`both_choices_violate_hard_bound=True`) routes EXCLUSIVELY to `both_choices_invalid_reframe`
        (NEVER masquerades as `decision_reversal_cue`, NEVER acts as an automatic override) and resolves EACH
        named violation ref individually to its own distinct, alias-collapsed, verified same-project receipt.
      - Valuation-reversal cue requires owner/policy-supplied `[tattle_value_info_lo, tattle_value_info_hi]` in
        the exact same `cost_unit`, finite bounded `p_avoid`, `avoidable_cost`, `check_cost`, and strict clearing
        of `+-eff_floor` across measurement uncertainty at BOTH endpoints.
      - Hard suppresses uncertainty alone, ties, prose-only, fabricated bounds, missing fields, non-reversible,
        expired/resolved decisions, unverified `[U]` receipts, <2 alias-collapsed verified receipts, and FA-5 grace.
    """
    if not isinstance(dr, dict):
        return None, "dr_not_structured_dict"
    if dr.get("triggered") is not True:
        return None, "dr_flag_not_true"
    if "decision_resolved" in dr and dr["decision_resolved"] is not None:
        if not isinstance(dr["decision_resolved"], bool):
            return None, "dr_invalid_decision_resolved_type"
        if dr["decision_resolved"] is True:
            return None, "dr_decision_already_resolved"
    for bk in ("both_choices_violate_hard_bound", "check_violates_bound", "proceed_violates_bound"):
        if bk in dr and dr[bk] is not None and not isinstance(dr[bk], bool):
            return None, f"dr_invalid_bool_field({bk})"

    exp_raw = str(dr.get("expires_on") or "").strip()
    if exp_raw:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp_raw):
            exp_ep = epoch(exp_raw + "T23:59:59Z")
        else:
            exp_ep = epoch(exp_raw)
        if exp_ep is None or now_ep > exp_ep:
            return None, "dr_expired"

    if src_created_ep is None or (now_ep - src_created_ep) > max_src_age_s:
        return None, "dr_stale_source"
    age_m = (now_ep - src_created_ep) / 60.0
    if age_m < grace_min:
        return None, f"fa5_within_lead_grace_window({age_m:.1f}m<{grace_min:g}m)"

    decision_id = " ".join(str(dr.get("decision_id") or "").split()).strip()[:100]
    if not decision_id:
        return None, "dr_missing_decision_id"
    disp_rsn = lead_disp_fn(division, decision_id, str(dr.get("violated_hard_bound") or dr.get("witness_ref") or ""))
    if disp_rsn:
        return None, disp_rsn

    surface = str(dr.get("failure_surface") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if surface not in DECISION_REVERSAL_SURFACES:
        return None, f"dr_invalid_failure_surface({surface or 'empty'})"

    check_action = " ".join(str(dr.get("check_action") or "").split()).strip()[:200]
    proceed_action = " ".join(str(dr.get("proceed_action") or "").split()).strip()[:200]
    if not check_action or not proceed_action or check_action.lower() == proceed_action.lower():
        return None, "dr_missing_or_identical_check_vs_proceed"

    cost_unit = " ".join(str(dr.get("cost_unit") or "").split()).strip()[:40]
    if not cost_unit:
        return None, "dr_missing_cost_unit"

    third_frame = " ".join(str(dr.get("third_framing_option") or "").split()).strip()[:280]
    default_silent = " ".join(str(dr.get("default_if_silent") or "").split()).strip()[:200]
    crisp_q = " ".join(str(dr.get("crisp_question") or "").split()).strip()[:240]
    if not third_frame or not default_silent or not crisp_q:
        return None, "dr_missing_required_cue_framing_fields"

    base_fl_d = _parse_opt_decimal(mat_floor)
    if base_fl_d is None or base_fl_d <= 0:
        return None, "dr_non_positive_materiality_floor"
    item_fl_d = None
    if "materiality_floor" in dr and dr["materiality_floor"] is not None:
        item_fl_d = _parse_opt_decimal(dr["materiality_floor"])
        if item_fl_d is None or item_fl_d <= 0:
            return None, "dr_invalid_item_materiality_floor"
    eff_floor_d = max(base_fl_d, item_fl_d) if item_fl_d is not None else base_fl_d

    both_invalid = (dr.get("both_choices_violate_hard_bound") is True) or (
        dr.get("check_violates_bound") is True and dr.get("proceed_violates_bound") is True
    )

    # Gather evidence links (including explicit violation / receipt refs) and verify >=2 alias-collapsed verified receipts
    extra_ev = []
    for k in ("evidence_refs", "backing_refs"):
        if isinstance(dr.get(k), list):
            extra_ev.extend(dr[k])
    if both_invalid:
        for rk, lbl in (("check_violation_ref", "check violates hard bound"), ("proceed_violation_ref", "proceed violates hard bound")):
            rv = " ".join(str(dr.get(rk) or "").split()).strip()[:100]
            if rv:
                extra_ev.append({"id": rv, "label": lbl})
    ev_links, backing_n = _extract_tattle_evidence(evidence_raw, extra=extra_ev)
    if len(ev_links) < 3 or backing_n < 2:
        return None, f"dr_insufficient_evidence(links={len(ev_links)},backing={backing_n})"

    ref_ids = [ev["id"] for ev in ev_links]
    for rk in ("check_violation_ref", "proceed_violation_ref", "witness_ref"):
        rv = str(dr.get(rk) or "").strip()
        if rv:
            ref_ids.append(rv)
    distinct_v, unverified_u, canon_keys = _resolve_distinct_verified_receipts(store, project, ref_ids)
    if unverified_u:
        bad = ",".join(f"{e['id']}[U]" for e in unverified_u[:3])
        return None, f"dr_unverified_U_backing_entry({bad})"
    if len(distinct_v) < 2:
        return None, f"dr_need_2_distinct_verified_receipts(got={len(distinct_v)})"

    # --- Branch B (Addendum Edge Case): BOTH check AND proceed violate the SAME hard bound -> distinct reframe cue ---
    if both_invalid:
        vbound = " ".join(str(dr.get("violated_hard_bound") or "").split()).strip()[:140]
        c_bound = " ".join(str(dr.get("check_violation_bound") or "").split()).strip()[:140]
        p_bound = " ".join(str(dr.get("proceed_violation_bound") or "").split()).strip()[:140]
        c_ref = " ".join(str(dr.get("check_violation_ref") or "").split()).strip()[:100]
        p_ref = " ".join(str(dr.get("proceed_violation_ref") or "").split()).strip()[:100]
        if not vbound or not c_bound or not p_bound:
            return None, "dr_both_invalid_missing_hard_bound"
        if c_bound.lower() != vbound.lower() or p_bound.lower() != vbound.lower():
            return None, "dr_both_invalid_mismatched_hard_bounds"
        if not c_ref or not p_ref or c_ref.lower() == p_ref.lower():
            return None, "dr_both_invalid_need_distinct_check_and_proceed_refs"
        # Strict individual violation-ref binding: EACH named ref MUST resolve to its own distinct verified same-project receipt!
        c_v, c_u, c_keys = _resolve_distinct_verified_receipts(store, project, [c_ref])
        if c_u or len(c_v) < 1:
            return None, f"dr_both_invalid_check_ref_unverified({c_ref})"
        p_v, p_u, p_keys = _resolve_distinct_verified_receipts(store, project, [p_ref])
        if p_u or len(p_v) < 1:
            return None, f"dr_both_invalid_proceed_ref_unverified({p_ref})"
        pair_v, pair_u, pair_keys = _resolve_distinct_verified_receipts(store, project, [c_ref, p_ref])
        if pair_u or len(pair_v) < 2:
            return None, f"dr_both_invalid_refs_alias_same_receipt({c_ref},{p_ref})"

        cost_thr_d = _parse_opt_decimal(dr.get("cost_threshold"))
        mat_imp_d = _parse_opt_decimal(dr.get("material_impact"))
        if cost_thr_d is None or cost_thr_d <= 0:
            return None, "dr_both_invalid_missing_positive_cost_threshold"
        if mat_imp_d is None or not (mat_imp_d > eff_floor_d):
            return None, f"dr_both_invalid_not_material(impact={_dec_str(mat_imp_d)},floor={_dec_str(eff_floor_d)})"

        fp = hashlib.sha256(
            f"tattle:v1:both_invalid:{project}:{division}:{decision_id.lower()}:{vbound.lower()}:{'|'.join(pair_keys)}".encode("utf-8")
        ).hexdigest()[:24]
        cue = {
            "cue_kind": "both_choices_invalid_reframe",
            "failure_surface": surface,
            "decision_id": decision_id,
            "check_action": check_action,
            "proceed_action": proceed_action,
            "violated_hard_bound": vbound,
            "check_violation_ref": c_ref,
            "proceed_violation_ref": p_ref,
            "check_violation_entry_id": c_v[0]["id"],
            "proceed_violation_entry_id": p_v[0]["id"],
            "cost_threshold": float(cost_thr_d),
            "cost_unit": cost_unit,
            "material_impact": float(mat_imp_d),
            "materiality_floor": float(eff_floor_d),
            "third_framing_option": third_frame,
            "default_if_silent": default_silent,
            "crisp_question": crisp_q,
            "distinct_verified_count": len(distinct_v),
            "review_only": True,
            "permission_to_act": False,
            "automatic_override": False,
        }
        cs_dict = {
            "unit": cost_unit,
            "cost_threshold": float(cost_thr_d),
            "material_impact": float(mat_imp_d),
            "materiality_floor": float(eff_floor_d),
            "unknown_fields": [],
        }
        cost_line = f"cost_threshold={_dec_str(cost_thr_d)} {cost_unit}; material_impact={_dec_str(mat_imp_d)} (>floor {_dec_str(eff_floor_d)}); default_if_silent={default_silent}"
        conseq = " ".join(str(dr.get("consequence") or "").split()).strip()[:240] or (
            f"Both check ({check_action}) and proceed ({proceed_action}) violate hard bound {vbound}; requires human reframe (0 automatic override)"
        )
        return {
            "rank": (0, src_created_ep),
            "project": project,
            "division": division,
            "trigger_kind": "both_choices_invalid_reframe",
            "fingerprint": fp,
            "advisory_id": advisory_id,
            "target_id": decision_id,
            "witness_ref": f"{c_v[0]['id']},{p_v[0]['id']}"[:120],
            "title": (str(dr.get("title") or title_fallback or f"Both check and proceed violate {vbound}")).strip()[:200],
            "why": f"Both check ({c_v[0]['id']}) and proceed ({p_v[0]['id']}) violate hard bound {vbound} on {surface} (impact={_dec_str(mat_imp_d)}>{_dec_str(eff_floor_d)} {cost_unit}; unreviewed {age_m:.0f}m>={grace_min:g}m)",
            "consequence": conseq,
            "cost_summary": cs_dict,
            "cost_line": cost_line,
            "evidence": ev_links,
            "cue": cue,
            "fa_metrics": {},
        }, ""

    # --- Branch A: Uncertainty-robust Valuation-Reversal Cue (exact Decimal arithmetic; zero float rounding drift!) ---
    if dr.get("reversible") is not True:
        return None, "dr_not_reversible"
    what_misses = " ".join(str(dr.get("what_check_misses") or "").split()).strip()[:280]
    if not what_misses:
        return None, "dr_missing_what_check_misses"

    # Policy-supplied valuation band ONLY (zero fabricated agent bounds; non-negative + exact unit match required!)
    val_lo_d = _parse_opt_decimal(tcfg.get("tattle_value_info_lo"))
    val_hi_d = _parse_opt_decimal(tcfg.get("tattle_value_info_hi"))
    val_unit = str(tcfg.get("tattle_value_info_unit") or "").strip()
    if val_lo_d is None or val_hi_d is None or not val_unit:
        return None, "dr_policy_value_band_unconfigured"
    if val_lo_d < Decimal("0") or not (val_lo_d < val_hi_d):
        return None, f"dr_policy_value_band_invalid({_dec_str(val_lo_d)},{_dec_str(val_hi_d)})"
    if val_unit.lower() != cost_unit.lower():
        return None, f"dr_policy_unit_mismatch(policy={val_unit},item={cost_unit})"

    p_lo_d = _parse_opt_decimal(dr.get("p_avoid_lo"))
    p_hi_d = _parse_opt_decimal(dr.get("p_avoid_hi"))
    av_lo_d = _parse_opt_decimal(dr.get("avoidable_cost_lo"))
    av_hi_d = _parse_opt_decimal(dr.get("avoidable_cost_hi"))
    ck_lo_d = _parse_opt_decimal(dr.get("check_cost_lo"))
    ck_hi_d = _parse_opt_decimal(dr.get("check_cost_hi"))
    if None in (p_lo_d, p_hi_d, av_lo_d, av_hi_d, ck_lo_d, ck_hi_d):
        return None, "dr_missing_bounded_cost_or_prob"
    if not (Decimal("0") <= p_lo_d <= p_hi_d <= Decimal("1")):
        return None, f"dr_invalid_p_avoid_bounds({_dec_str(p_lo_d)},{_dec_str(p_hi_d)})"
    if not (Decimal("0") < av_lo_d <= av_hi_d):
        return None, f"dr_invalid_avoidable_cost_bounds({_dec_str(av_lo_d)},{_dec_str(av_hi_d)})"
    if not (Decimal("0") <= ck_lo_d <= ck_hi_d):
        return None, f"dr_invalid_check_cost_bounds({_dec_str(ck_lo_d)},{_dec_str(ck_hi_d)})"

    # Exact Decimal bounded expected savings: E[savings] = p(avoid) * avoidable_cost - all_in_check_cost
    exp_sav_lo_d = p_lo_d * av_lo_d - ck_hi_d
    exp_sav_hi_d = p_hi_d * av_hi_d - ck_lo_d
    net_low_hi_d = exp_sav_hi_d + val_lo_d   # strict < -eff_floor (exact equality suppresses!)
    net_high_lo_d = exp_sav_lo_d + val_hi_d  # strict > +eff_floor (exact equality suppresses!)
    if not (net_low_hi_d < -eff_floor_d and net_high_lo_d > eff_floor_d):
        return None, (
            f"dr_uncertainty_alone_or_below_floor("
            f"low_hi={_dec_str(net_low_hi_d)},high_lo={_dec_str(net_high_lo_d)},floor={_dec_str(eff_floor_d)})"
        )

    be_lo_d = -exp_sav_hi_d
    be_hi_d = -exp_sav_lo_d
    if ck_hi_d < av_lo_d:
        q2_cmp = "YES"
    elif ck_lo_d >= av_hi_d:
        q2_cmp = "NO"
    else:
        q2_cmp = "OVERLAP"

    fp = hashlib.sha256(
        f"tattle:v1:decision_reversal:{project}:{division}:{decision_id.lower()}:{surface}:{'|'.join(canon_keys)}".encode("utf-8")
    ).hexdigest()[:24]
    cue = {
        "cue_kind": "decision_reversal_cue",
        "failure_surface": surface,
        "decision_id": decision_id,
        "reversible": True,
        "q1_cheapest_observation": check_action,
        "next_operation": proceed_action,
        "q2_observation_cheaper_than_operation": q2_cmp,
        "p_avoid_range": [float(p_lo_d), float(p_hi_d)],
        "avoidable_cost_range": [float(av_lo_d), float(av_hi_d)],
        "check_cost_range": [float(ck_lo_d), float(ck_hi_d)],
        "expected_savings_range": [float(exp_sav_lo_d), float(exp_sav_hi_d)],
        "policy_value_band": [float(val_lo_d), float(val_hi_d)],
        "breakeven_range": {"lo": float(be_lo_d), "hi": float(be_hi_d), "unit": cost_unit},
        "net_under_low_hi": float(net_low_hi_d),
        "net_under_high_lo": float(net_high_lo_d),
        "materiality_floor": float(eff_floor_d),
        "cost_unit": cost_unit,
        "what_check_misses": what_misses,
        "third_framing_option": third_frame,
        "default_if_silent": default_silent,
        "crisp_question": crisp_q,
        "distinct_verified_count": len(distinct_v),
        "review_only": True,
        "permission_to_act": False,
        "automatic_override": False,
    }
    cs_dict = {
        "unit": cost_unit,
        "expected_savings_lo": float(exp_sav_lo_d),
        "expected_savings_hi": float(exp_sav_hi_d),
        "breakeven_extra_value_lo": float(be_lo_d),
        "breakeven_extra_value_hi": float(be_hi_d),
        "policy_value_lo": float(val_lo_d),
        "policy_value_hi": float(val_hi_d),
        "materiality_floor": float(eff_floor_d),
        "unknown_fields": [],
    }
    cost_line = (
        f"unit={cost_unit}; check=[{_dec_str(ck_lo_d)},{_dec_str(ck_hi_d)}] vs avoidable_op=[{_dec_str(av_lo_d)},{_dec_str(av_hi_d)}]; "
        f"E[savings]=[{_dec_str(exp_sav_lo_d)},{_dec_str(exp_sav_hi_d)}]; breakeven=[{_dec_str(be_lo_d)},{_dec_str(be_hi_d)}] "
        f"in policy [{_dec_str(val_lo_d)},{_dec_str(val_hi_d)}] (floor>{_dec_str(eff_floor_d)})"
    )
    conseq = " ".join(str(dr.get("consequence") or "").split()).strip()[:240] or (
        f"Low policy valuation ({_dec_str(val_lo_d)} {cost_unit}) favors proceed; high ({_dec_str(val_hi_d)} {cost_unit}) favors check ({check_action})"
    )
    return {
        "rank": (1, src_created_ep),
        "project": project,
        "division": division,
        "trigger_kind": "decision_reversal_cue",
        "fingerprint": fp,
        "advisory_id": advisory_id,
        "target_id": decision_id,
        "witness_ref": str(dr.get("witness_ref") or f"breakeven:[{_dec_str(be_lo_d)},{_dec_str(be_hi_d)}]{cost_unit}")[:120],
        "title": (str(dr.get("title") or title_fallback or f"Valuation-reversal cue on {decision_id}")).strip()[:200],
        "why": (
            f"Policy valuation shift [{_dec_str(val_lo_d)},{_dec_str(val_hi_d)}] {cost_unit} crosses break-even "
            f"[{_dec_str(be_lo_d)},{_dec_str(be_hi_d)}] across uncertainty (low_hi={_dec_str(net_low_hi_d)}<-{_dec_str(eff_floor_d)}, "
            f"high_lo=+{_dec_str(net_high_lo_d)}>+{_dec_str(eff_floor_d)}; surface={surface}; unreviewed {age_m:.0f}m>={grace_min:g}m)"
        ),
        "consequence": conseq,
        "cost_summary": cs_dict,
        "cost_line": cost_line,
        "evidence": ev_links,
        "cue": cue,
        "fa_metrics": {},
    }, ""


def _build_tattle_prompt(cand):
    """Render concise human-readable owner inbox text (leads with plain question, costs, break-even, framing, review-only)."""
    ev_parts = [f"{e['id']} ({e['label'][:64]})" if e.get("label") and e["label"] != e["id"] else e["id"]
                for e in (cand.get("evidence") or [])[:5]]
    tk = cand.get("trigger_kind") or ""
    cue = cand.get("cue") if isinstance(cand.get("cue"), dict) else {}
    if tk == "decision_reversal_cue" and cue:
        be = cue.get("breakeven_range") or {}
        pb = cue.get("policy_value_band") or [None, None]
        ck_r = cue.get("check_cost_range") or [None, None]
        av_r = cue.get("avoidable_cost_range") or [None, None]
        u = cue.get("cost_unit") or ""
        lines = [
            f"[REVIEW ONLY; permission_to_act=false] {cand['project']}/{cand['division']} ({cue.get('failure_surface')}): {cue.get('crisp_question')}",
            f"Costs ({u}): Q1 check={cue.get('q1_cheapest_observation')} [{ck_r[0]:g}..{ck_r[1]:g}] vs op={cue.get('next_operation')} [{av_r[0]:g}..{av_r[1]:g}] | Q2 cheaper? {cue.get('q2_observation_cheaper_than_operation')}",
            f"Break-even extra value: [{be.get('lo'):g}..{be.get('hi'):g}] {u} inside policy [{pb[0]:g}..{pb[1]:g}] {u} (floor>{cue.get('materiality_floor'):g}) | Check misses: {cue.get('what_check_misses')}",
            f"Default if silent: {cue.get('default_if_silent')} | Third framing (both wrong if): {cue.get('third_framing_option')}",
            f"Evidence ({len(ev_parts)}): " + "; ".join(ev_parts),
            "Choices (review-only cue; no permission to act, launch, spend, or veto): review | keep | defer",
        ]
        return "\n".join(lines)
    if tk == "both_choices_invalid_reframe" and cue:
        u = cue.get("cost_unit") or ""
        lines = [
            f"[REFRAME REQUIRED — REVIEW ONLY; permission_to_act=false; automatic_override=false] {cand['project']}/{cand['division']} ({cue.get('failure_surface')}): {cue.get('crisp_question')}",
            f"Shared hard bound violated: {cue.get('violated_hard_bound')} | Cost threshold: {cue.get('cost_threshold'):g} {u} (impact={cue.get('material_impact'):g} > floor {cue.get('materiality_floor'):g})",
            f"Both invalid: check ({cue.get('check_action')}, ref={cue.get('check_violation_ref')}) AND proceed ({cue.get('proceed_action')}, ref={cue.get('proceed_violation_ref')})",
            f"Default if silent: {cue.get('default_if_silent')} | Third framing / reframe: {cue.get('third_framing_option')}",
            f"Evidence ({len(ev_parts)}): " + "; ".join(ev_parts),
            "Choices (review-only reframe cue; no automatic override, launch, spend, or veto): review | keep | defer",
        ]
        return "\n".join(lines)
    fa_m = cand.get("fa_metrics") or {}
    net_s = (
        f" | paid_improvement=+{fa_m['paid_improvement']:g} (>floor {fa_m['materiality_floor']:g}), "
        f"index_overhead_net=+{fa_m['index_overhead_net']:g}, distinct_T={fa_m['distinct_t_count']}"
        if fa_m else ""
    )
    lines = [
        f"[Hey Human — Still what you want?] {cand['project']}/{cand['division']}: {cand['title']}",
        f"Why ({cand['trigger_kind']}): {cand['why']}{net_s}",
        f"Consequence: {cand['consequence']}",
        f"Cost/Unknowns: {cand['cost_line']}",
        f"Evidence ({len(ev_parts)}): " + "; ".join(ev_parts),
        "Choices (non-destructive; 0 auto-launch/veto/spend): review | keep | defer",
    ]
    return "\n".join(lines)


def evaluate_owner_tattles(hub, project, *, dry_run=False, ignore_opt_in=False, now_s=None):
    """Deterministic project-local owner-only attention escalation ('tattle' ping) on exceptional structured evidence.

    Enforces ALL fail-closed FA-1..FA-7 false-alarm guards:
      FA-1: Explicit numeric net/paid improvement > 0 AND index/overhead net > 0 (blocks raw-win / net-loss).
      FA-2: belnap='T' on >=2 alias-collapsed distinct receipt identities with numeric cost fields (fail closed on U / unknown).
      FA-3: Paid delta strictly above explicit materiality floor (> 0; rejects noise-floor deltas).
      FA-4: Candidate strictly beats active global division incumbent (blocks local sub-comparison wins trailing global champ).
      FA-5: Lead-custody grace window elapsed with NO lead accept/defer/close disposition (optional opt-in stale-accepted).
      FA-6: Permanent content-addressed incident dedupe (`UNIQUE(project, fingerprint)`) + <=1 unacked owner ping cap across restarts.
      FA-7: Read-only non-blocking owner-inbox attention ping only (`review` / `keep` / `defer`; zero auto-action/launch/veto/spend).
    """
    store = hub.s
    ensure_schema(store)
    now_ep = time.time() if now_s is None else float(now_s)
    cfg = get_loop_config(store, project)
    tcfg = _tattle_config_summary(cfg)

    if not dry_run:
        ignore_opt_in = False  # Real emissions ALWAYS require explicit project opt-in

    open_rows = _reconcile_tattle_decisions(store, project, dry_run=dry_run)
    open_count = len(open_rows)
    max_active = int(tcfg["tattle_max_active"])
    cool_min = float(tcfg["tattle_cooldown_minutes"])
    grace_min = float(tcfg["tattle_grace_minutes"])
    inc_stale_acc = bool(tcfg["tattle_include_stale_accepted"])
    stale_acc_min = float(tcfg["tattle_stale_accepted_minutes"])
    min_conf = float(tcfg["tattle_min_confidence"])
    mat_floor = float(tcfg["tattle_materiality_floor"])
    max_src_age_s = float(tcfg["tattle_source_max_age_hours"]) * 3600.0

    last_row = store.one("SELECT MAX(created_at) AS ts FROM league_tattles WHERE project=?", (project,))
    last_ep = epoch(last_row["ts"]) if (last_row and last_row.get("ts")) else None
    cool_rem_min = 0.0
    if last_ep is not None and (now_ep - last_ep) < cool_min * 60.0:
        cool_rem_min = round((cool_min * 60.0 - (now_ep - last_ep)) / 60.0, 2)

    base_out = {
        "schema": TATTLE_SCHEMA,
        "project": project,
        "dry_run": bool(dry_run),
        "tattle_enabled": bool(tcfg["tattle_enabled"]),
        "config": tcfg,
        "helper_defaults": dict(TATTLE_HELPER_DEFAULTS),
        "boundaries": dict(TATTLE_BOUNDARIES),
        "side_effects": dict(TATTLE_NO_SIDE_EFFECTS),
        "open_count": open_count,
        "max_active": max_active,
        "cooldown_active": cool_rem_min > 0.0,
        "cooldown_remaining_minutes": cool_rem_min,
        "candidates": [],
        "would_emit": [],
        "emitted": [],
        "suppressed": [],
        "skipped_reason": "",
    }

    if not tcfg["tattle_enabled"] and not ignore_opt_in:
        base_out["skipped_reason"] = "opt_in_disabled"
        return base_out

    raw_candidates = []
    suppressed = []
    seen_fps = set()

    # Load lead-disposed advisories (ACCEPTED_FOR_REVIEW / DEFERRED / SUPERSEDED) to enforce FA-5 across direct contradictions too
    disposed_advs = store.q(
        "SELECT id, division, status, decision_note, deferred_until, decision_meta_json "
        "FROM league_advisories WHERE project=? AND status IN ('ACCEPTED_FOR_REVIEW','DEFERRED','SUPERSEDED')",
        (project,),
    )

    def _lead_disposition_covers(div, target_id, witness_ref):
        t_low = str(target_id or "").strip().lower()
        w_low = str(witness_ref or "").strip().lower()
        for da in disposed_advs:
            if da["status"] == "DEFERRED":
                du = da.get("deferred_until") or ""
                du_ep = epoch(du) if du else None
                if du_ep is not None and now_ep >= du_ep:
                    continue
            if da["division"] not in ("*", div):
                continue
            adm = _json_loads(da.get("decision_meta_json"), {})
            if not isinstance(adm, dict):
                adm = {}
            if t_low and (
                str(adm.get("contradicts_entry_id") or "").strip().lower() == t_low
                or str((adm.get("decision_reversal") or {}).get("decision_id") or "").strip().lower() == t_low
            ):
                if not w_low or str(adm.get("witness_ref") or "").strip().lower() == w_low or str((adm.get("decision_reversal") or {}).get("violated_hard_bound") or "").strip().lower() == w_low:
                    return f"fa5_lead_disposition({da['status'].lower()}:{da['id']})"
        return ""

    # --- Trigger (a1): Direct verified [T] receipt contradicting an active trusted champion ---
    divs = store.q(
        "SELECT slug, title, trusted_champion_id FROM league_divisions "
        "WHERE project=? AND trusted_champion_id != ''",
        (project,),
    )
    for d in divs:
        slug = d["slug"]
        champ_id = d["trusted_champion_id"]
        champ = store.one("SELECT * FROM league_entries WHERE id=? AND project=?", (champ_id, project))
        if not champ:
            continue
        entries = store.q(
            "SELECT * FROM league_entries WHERE project=? AND division=? AND belnap='T' AND id!=? "
            "ORDER BY updated_at DESC LIMIT 40",
            (project, slug, champ_id),
        )
        for e in entries:
            if not _has_receipt(e):
                continue
            sec = _json_loads(e.get("secondary_json"), {})
            if not isinstance(sec, dict):
                continue
            c_target = str(sec.get("contradicts_entry_id") or "").strip()
            if c_target != champ_id:
                continue
            is_vcon = (_parse_opt_bool(sec.get("verified_contradiction")) is True)
            is_pfail = (_parse_opt_bool(sec.get("parity_failed")) is True)
            is_dfail = (_parse_opt_bool(sec.get("decode_verified")) is False)
            if not (is_vcon or is_pfail or is_dfail):
                continue
            wref = " ".join(str(sec.get("witness_ref") or "").split()).strip()[:120]
            if not wref:
                suppressed.append({"source": e["id"], "reason": "missing_witness_ref"})
                continue
            src_ep = epoch(e.get("updated_at") or e.get("created_at"))
            if src_ep is None or (now_ep - src_ep) > max_src_age_s:
                suppressed.append({"source": e["id"], "reason": "stale_source"})
                continue
            # FA-5: Lead-custody grace window MUST elapse before tattling
            age_m = (now_ep - src_ep) / 60.0
            if age_m < grace_min:
                suppressed.append({"source": e["id"], "reason": f"fa5_within_lead_grace_window({age_m:.1f}m<{grace_min:g}m)"})
                continue
            # Check if a newer entry on the same division resolved/superseded this contradiction
            newer_res = store.one(
                "SELECT id FROM league_entries WHERE project=? AND division=? AND updated_at > ? AND id NOT IN (?, ?) LIMIT 1",
                (project, slug, e["updated_at"], e["id"], champ_id),
            )
            if newer_res:
                suppressed.append({"source": e["id"], "reason": f"fa5_resolved_by_newer_entry:{newer_res['id']}"})
                continue
            disp_rsn = _lead_disposition_covers(slug, champ_id, wref)
            if disp_rsn:
                suppressed.append({"source": e["id"], "reason": disp_rsn})
                continue
            ev_extra = [
                {"id": champ_id, "label": f"active [T:CHAMP] {champ['name']}"},
                {"id": e["id"], "label": f"contradicting verified receipt {e['name']}"},
                {"id": wref, "label": "explicit contradiction witness"},
            ]
            if e.get("attest_id"):
                ev_extra.append({"id": e["attest_id"], "label": "verified attest receipt"})
            elif e.get("job_id"):
                ev_extra.append({"id": e["job_id"], "label": "verified job"})
            elif e.get("receipt_sha256"):
                ev_extra.append({"id": f"sha:{e['receipt_sha256'][:12]}", "label": "verified receipt sha256"})
            ev_links, backing_n = _extract_tattle_evidence(ev_extra)
            if len(ev_links) < 3 or backing_n < 2:
                suppressed.append({"source": e["id"], "reason": "insufficient_evidence_links"})
                continue
            cs_dict, cost_line = _extract_tattle_cost_summary(entry_row=e)
            ok_fa, fa_rsn, _dt, canon_keys, fa_metrics = _verify_tattle_fa1_to_fa4(
                store, project, slug,
                trigger_kind="verified_material_contradiction",
                ref_ids=[champ_id, e["id"]],
                candidate_entry_id=str(sec.get("candidate_entry_id") or "").strip(),
                target_id=champ_id,
                cost_summary=cs_dict,
                dm={},
                entry_row=e,
                materiality_floor=mat_floor,
            )
            if not ok_fa:
                suppressed.append({"source": e["id"], "reason": fa_rsn})
                continue
            # FA-6: Content-addressed incident fingerprint from canonical receipt identities + target + witness
            fp = hashlib.sha256(
                f"tattle:v1:contradiction:{project}:{slug}:{champ_id}:{wref.lower()}:{'|'.join(canon_keys)}".encode("utf-8")
            ).hexdigest()[:24]
            if fp in seen_fps:
                suppressed.append({"source": e["id"], "fingerprint": fp, "reason": "duplicate_in_batch"})
                continue
            seen_fps.add(fp)
            flags = [k for k, v in (("verified_contradiction", is_vcon), ("parity_failed", is_pfail), ("decode_verified=false", is_dfail)) if v]
            raw_candidates.append({
                "rank": (0, src_ep),
                "project": project,
                "division": slug,
                "trigger_kind": "verified_material_contradiction",
                "fingerprint": fp,
                "advisory_id": "",
                "target_id": champ_id,
                "witness_ref": wref,
                "title": f"Active champion {champ['name']} ({champ_id}) contradicted by verified receipt {e['name']} ({e['id']})",
                "why": f"Verified [T] receipt {e['id']} flagged {', '.join(flags)} against active [T:CHAMP] {champ_id} (witness={wref}, unaddressed {age_m:.0f}m>={grace_min:g}m)",
                "consequence": f"Active champion {champ['name']} on {project}/{slug} may be invalid if kept without review",
                "cost_summary": cs_dict,
                "cost_line": cost_line,
                "evidence": ev_links,
                "fa_metrics": fa_metrics,
            })

    # --- Advisory-backed Triggers (a2), (b1), and optional opt-in (b2) ---
    adv_statuses = ("OPEN", "ACCEPTED_FOR_REVIEW") if inc_stale_acc else ("OPEN",)
    adv_rows = store.q(
        f"SELECT * FROM league_advisories WHERE project=? AND status IN ({','.join('?' for _ in adv_statuses)}) "
        "ORDER BY priority ASC, COALESCE(confidence, 0.0) DESC, created_at ASC LIMIT 50",
        (project, *adv_statuses),
    )
    for adv in adv_rows:
        aid = adv["id"]
        st = adv["status"]
        if _advisory_is_expired(adv, now_ep):
            suppressed.append({"source": aid, "reason": "advisory_expired"})
            continue
        upd_ep = epoch(adv.get("updated_at") or adv.get("created_at"))
        cre_ep = epoch(adv.get("created_at"))
        if upd_ep is None or cre_ep is None or (now_ep - upd_ep) > max_src_age_s:
            suppressed.append({"source": aid, "reason": "stale_source"})
            continue
        dm = _json_loads(adv.get("decision_meta_json"), {})
        if not isinstance(dm, dict):
            dm = {}
        traces = _json_loads(adv.get("traces_json"), [])
        ev_links, backing_n = _extract_tattle_evidence(traces)
        if len(ev_links) < 3 or backing_n < 2:
            suppressed.append({"source": aid, "reason": f"insufficient_independent_evidence(links={len(ev_links)},backing={backing_n})"})
            continue

        cs_dict, cost_line = _extract_tattle_cost_summary(adv_row=adv, dm=dm)
        div = adv["division"]
        wref = str(dm.get("witness_ref") or "").strip()
        cand_eid = str(dm.get("candidate_entry_id") or "").strip()
        ref_ids = [ev["id"] for ev in ev_links]
        if cand_eid:
            ref_ids.append(cand_eid)

        # Trigger #1822 (advisory-backed): separate explicit decision-reversal / both-choices-invalid cue
        dr_meta = dm.get("decision_reversal")
        if isinstance(dr_meta, dict) and dr_meta.get("triggered") is True:
            if st != "OPEN":
                suppressed.append({"source": aid, "reason": f"fa5_lead_disposition({st.lower()}:{aid})"})
                continue
            dr_opt_in = bool(tcfg.get("tattle_decision_reversal_enabled")) or (dry_run and ignore_opt_in)
            if not dr_opt_in:
                suppressed.append({"source": aid, "reason": "dr_opt_in_disabled"})
                continue
            dr_cand, dr_rsn = _evaluate_decision_reversal_payload(
                store, project, div, dr_meta,
                source_id=aid, title_fallback=adv["title"], evidence_raw=traces,
                tcfg=tcfg, mat_floor=mat_floor, now_ep=now_ep, src_created_ep=cre_ep,
                grace_min=grace_min, max_src_age_s=max_src_age_s,
                lead_disp_fn=_lead_disposition_covers, advisory_id=aid,
            )
            if not dr_cand:
                suppressed.append({"source": aid, "reason": dr_rsn})
                continue
            if dr_cand["fingerprint"] in seen_fps:
                suppressed.append({"source": aid, "fingerprint": dr_cand["fingerprint"], "reason": "duplicate_in_batch"})
                continue
            seen_fps.add(dr_cand["fingerprint"])
            raw_candidates.append(dr_cand)
            continue

        # Trigger (a2): Explicit verified material contradiction on an active decision (advisory-backed)
        if st == "OPEN" and dm.get("verified_contradiction") is True:
            ctgt = str(dm.get("contradicts_entry_id") or "").strip()
            active_tgt = _is_active_contradiction_target(store, project, div, ctgt, self_advisory_id=aid)
            if not active_tgt or not wref:
                suppressed.append({"source": aid, "reason": "contradiction_target_not_active_or_no_witness"})
                continue
            tgt_kind, tgt_div, tgt_id = active_tgt
            # FA-5: Lead-custody grace window MUST elapse before tattling
            age_m = (now_ep - cre_ep) / 60.0
            if age_m < grace_min:
                suppressed.append({"source": aid, "reason": f"fa5_within_lead_grace_window({age_m:.1f}m<{grace_min:g}m)"})
                continue
            ok_fa, fa_rsn, _dt, canon_keys, fa_metrics = _verify_tattle_fa1_to_fa4(
                store, project, tgt_div,
                trigger_kind="verified_material_contradiction",
                ref_ids=ref_ids + [tgt_id],
                candidate_entry_id=cand_eid,
                target_id=tgt_id,
                cost_summary=cs_dict,
                dm=dm,
                entry_row=None,
                materiality_floor=mat_floor,
            )
            if not ok_fa:
                suppressed.append({"source": aid, "reason": fa_rsn})
                continue
            fp = hashlib.sha256(
                f"tattle:v1:contradiction:{project}:{tgt_div}:{tgt_id}:{wref.lower()}:{'|'.join(canon_keys)}".encode("utf-8")
            ).hexdigest()[:24]
            if fp in seen_fps:
                suppressed.append({"source": aid, "fingerprint": fp, "reason": "duplicate_in_batch"})
                continue
            seen_fps.add(fp)
            conseq = dm.get("consequence") or f"Active {tgt_kind} {tgt_id} on {project}/{tgt_div} is contradicted by witness {wref}"
            raw_candidates.append({
                "rank": (0, cre_ep),
                "project": project,
                "division": tgt_div,
                "trigger_kind": "verified_material_contradiction",
                "fingerprint": fp,
                "advisory_id": aid,
                "target_id": tgt_id,
                "witness_ref": wref,
                "title": adv["title"][:200],
                "why": f"Verified contradiction on active {tgt_kind} {tgt_id} (advisory={aid}, witness={wref}, unreviewed {age_m:.0f}m>={grace_min:g}m)",
                "consequence": conseq[:240],
                "cost_summary": cs_dict,
                "cost_line": cost_line,
                "evidence": ev_links,
                "fa_metrics": fa_metrics,
            })
            continue

        # Trigger (b1)/(b2): Structured high-surprise / material corroborated upside check (ZERO prose parsing!)
        is_hs, hs_rsn = _tattle_is_high_surprise_structured(
            adv, dm, min_conf, cost_summary=cs_dict, materiality_floor=mat_floor,
        )
        if not is_hs:
            suppressed.append({"source": aid, "reason": hs_rsn})
            continue

        ok_fa, fa_rsn, _dt, canon_keys, fa_metrics = _verify_tattle_fa1_to_fa4(
            store, project, div,
            trigger_kind="unreviewed_high_surprise" if st == "OPEN" else "stale_accepted_no_followthrough",
            ref_ids=ref_ids,
            candidate_entry_id=cand_eid,
            target_id=adv.get("external_id") or aid,
            cost_summary=cs_dict,
            dm=dm,
            entry_row=None,
            materiality_floor=mat_floor,
        )
        if not ok_fa:
            suppressed.append({"source": aid, "reason": fa_rsn})
            continue

        # FA-6: Content-addressed fingerprint anchored on canonical backing receipt identities + division + witness/family
        content_anchor = "|".join(canon_keys) + f":{wref.lower() or (adv.get('family') or '').lower()}"
        fp = hashlib.sha256(f"tattle:v1:advisory:{project}:{div}:{content_anchor}".encode("utf-8")).hexdigest()[:24]

        if st == "OPEN":
            age_m = (now_ep - cre_ep) / 60.0
            if age_m < grace_min:
                suppressed.append({
                    "source": aid, "fingerprint": fp,
                    "reason": f"fa5_within_lead_grace_window({age_m:.1f}m<{grace_min:g}m)",
                })
                continue
            if fp in seen_fps:
                suppressed.append({"source": aid, "fingerprint": fp, "reason": "duplicate_in_batch"})
                continue
            seen_fps.add(fp)
            conseq = dm.get("consequence") or (
                f"Unresolved decision ({dm['unresolved_decision'][:160]}) left unreviewed for {age_m:.0f}m"
                if dm.get("unresolved_decision") else
                f"Corroborated {adv['category']} advisory {aid} aged {age_m:.0f}m without lead disposition"
            )
            raw_candidates.append({
                "rank": (1, -(adv.get("confidence") or 0.0), cre_ep),
                "project": project,
                "division": div,
                "trigger_kind": "unreviewed_high_surprise",
                "fingerprint": fp,
                "advisory_id": aid,
                "target_id": cand_eid or adv.get("external_id") or aid,
                "witness_ref": wref or (dm.get("missing_witness") or "")[:120],
                "title": adv["title"][:200],
                "why": f"{hs_rsn}; OPEN unreviewed {age_m:.0f}m >= {grace_min:g}m grace ({len(ev_links)} evidence links)",
                "consequence": conseq[:240],
                "cost_summary": cs_dict,
                "cost_line": cost_line,
                "evidence": ev_links,
                "fa_metrics": fa_metrics,
            })
        elif st == "ACCEPTED_FOR_REVIEW" and inc_stale_acc:
            dec_at = adv.get("decision_at") or ""
            dec_ep = epoch(dec_at) if dec_at else None
            if dec_ep is None:
                suppressed.append({"source": aid, "fingerprint": fp, "reason": "missing_decision_at"})
                continue
            acc_age_m = (now_ep - dec_ep) / 60.0
            if acc_age_m < stale_acc_min:
                suppressed.append({
                    "source": aid, "fingerprint": fp,
                    "reason": f"within_accepted_grace_window({acc_age_m:.1f}m<{stale_acc_min:g}m)",
                })
                continue
            has_ft, ft_rsn = _has_structured_followthrough(store, project, adv, dec_at)
            if has_ft:
                suppressed.append({"source": aid, "fingerprint": fp, "reason": f"structured_followthrough:{ft_rsn}"})
                continue
            if fp in seen_fps:
                suppressed.append({"source": aid, "fingerprint": fp, "reason": "duplicate_in_batch"})
                continue
            seen_fps.add(fp)
            conseq = dm.get("consequence") or (
                f"Accepted for review {acc_age_m:.0f}m ago by {adv.get('decision_by') or 'team'} with 0 structured follow-through"
            )
            raw_candidates.append({
                "rank": (2, -(adv.get("confidence") or 0.0), dec_ep),
                "project": project,
                "division": div,
                "trigger_kind": "stale_accepted_no_followthrough",
                "fingerprint": fp,
                "advisory_id": aid,
                "target_id": cand_eid or adv.get("external_id") or aid,
                "witness_ref": wref or (dm.get("missing_witness") or "")[:120],
                "title": adv["title"][:200],
                "why": f"{hs_rsn}; ACCEPTED_FOR_REVIEW {acc_age_m:.0f}m >= {stale_acc_min:g}m with 0 structured DB follow-through",
                "consequence": conseq[:240],
                "cost_summary": cs_dict,
                "cost_line": cost_line,
                "evidence": ev_links,
                "fa_metrics": fa_metrics,
            })

    # --- Trigger #1822 (receipt-backed): verified [T]/[F]/[B] entries carrying structured `decision_reversal` flag ---
    # Works directly on failure/boundary receipts ("where it fails, not just brine") with zero agent recall.
    dr_opt_in = bool(tcfg.get("tattle_decision_reversal_enabled")) or (dry_run and ignore_opt_in)
    dr_entries = store.q(
        "SELECT * FROM league_entries WHERE project=? AND belnap IN ('T','F','B') "
        "AND secondary_json LIKE '%decision_reversal%' ORDER BY updated_at DESC LIMIT 40",
        (project,),
    )
    for e in dr_entries:
        if not _has_receipt(e):
            continue
        sec = _json_loads(e.get("secondary_json"), {})
        if not isinstance(sec, dict):
            continue
        dr_meta = sec.get("decision_reversal")
        if not isinstance(dr_meta, dict) or dr_meta.get("triggered") is not True:
            continue
        if not dr_opt_in:
            suppressed.append({"source": e["id"], "reason": "dr_opt_in_disabled"})
            continue
        src_ep = epoch(e.get("updated_at") or e.get("created_at"))
        ev_seed = [{"id": e["id"], "label": f"verified [{e['belnap']}] receipt {e['name']}"}]
        if e.get("attest_id"):
            ev_seed.append({"id": e["attest_id"], "label": "verified attest receipt"})
        elif e.get("job_id"):
            ev_seed.append({"id": e["job_id"], "label": "verified job"})
        dr_cand, dr_rsn = _evaluate_decision_reversal_payload(
            store, project, e["division"], dr_meta,
            source_id=e["id"], title_fallback=f"{e['name']} ({e['id']})", evidence_raw=ev_seed,
            tcfg=tcfg, mat_floor=mat_floor, now_ep=now_ep, src_created_ep=src_ep,
            grace_min=grace_min, max_src_age_s=max_src_age_s,
            lead_disp_fn=_lead_disposition_covers, advisory_id="",
        )
        if not dr_cand:
            suppressed.append({"source": e["id"], "reason": dr_rsn})
            continue
        if dr_cand["fingerprint"] in seen_fps:
            suppressed.append({"source": e["id"], "fingerprint": dr_cand["fingerprint"], "reason": "duplicate_in_batch"})
            continue
        seen_fps.add(dr_cand["fingerprint"])
        raw_candidates.append(dr_cand)

    # Apply FA-6 permanent content-addressed fingerprint dedupe against persisted SQLite league_tattles
    eligible = []
    for cand in sorted(raw_candidates, key=lambda x: x["rank"]):
        fp_rsn = _tattle_suppressed_by_fingerprint(store, project, cand["fingerprint"], now_ep)
        if fp_rsn:
            suppressed.append({"source": cand.get("advisory_id") or cand.get("target_id"), "fingerprint": cand["fingerprint"], "reason": fp_rsn})
            continue
        cand["prompt_preview"] = _build_tattle_prompt(cand)
        eligible.append(cand)

    base_out["candidates"] = [
        {k: v for k, v in c.items() if k != "rank"} for c in eligible
    ]
    base_out["suppressed"] = suppressed

    if not eligible:
        base_out["skipped_reason"] = "no_eligible_incidents"
        return base_out
    if open_count >= max_active:
        base_out["skipped_reason"] = f"fa6_active_cap_reached({open_count}/{max_active})"
        return base_out
    if cool_rem_min > 0.0:
        base_out["skipped_reason"] = f"cooldown_active({cool_rem_min:g}m_remaining)"
        return base_out

    # Emit at most 1 owner attention ping per tick (no alert storms!)
    chosen = eligible[0]
    base_out["would_emit"] = [{k: v for k, v in chosen.items() if k != "rank"}]
    if dry_run:
        return base_out

    ts = iso_from_epoch(now_ep)
    tid = f"tat-{secrets.token_hex(4)}"
    did = new_id("d")
    prompt = chosen["prompt_preview"]
    with _LOCK:
        # Re-check permanent fingerprint & unacked cap inside lock to guarantee single-incident emission
        if _tattle_suppressed_by_fingerprint(store, project, chosen["fingerprint"], now_ep):
            base_out["skipped_reason"] = "fa6_duplicate_race_suppressed"
            return base_out
        open_now = len(_reconcile_tattle_decisions(store, project, dry_run=False))
        if open_now >= max_active:
            base_out["skipped_reason"] = f"fa6_active_cap_reached({open_now}/{max_active})"
            return base_out
        with store.tx():
            store.x(
                "INSERT INTO decisions(id,project,agent,question,options,created_at,blocking,pause_dispatch,expires_at) "
                "VALUES(?,?,?,?,?,?,0,0,NULL)",
                (did, project, "league-board", prompt, json.dumps(list(TATTLE_OWNER_CHOICES)), ts),
            )
            store.x(
                "INSERT INTO league_tattles(id,project,division,trigger_kind,fingerprint,advisory_id,target_id,"
                "witness_ref,title,summary,consequence,cost_summary_json,evidence_json,cue_json,decision_id,status,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'OPEN',?,?)",
                (
                    tid, project, chosen["division"], chosen["trigger_kind"], chosen["fingerprint"],
                    chosen.get("advisory_id") or "", chosen.get("target_id") or "", chosen.get("witness_ref") or "",
                    chosen["title"], prompt, chosen["consequence"],
                    json.dumps(chosen["cost_summary"], sort_keys=True),
                    json.dumps(chosen["evidence"], sort_keys=True),
                    json.dumps(chosen.get("cue") or {}, sort_keys=True),
                    did, ts, ts,
                ),
            )
        if hasattr(hub, "notify"):
            try:
                hub.notify(
                    "league-board",
                    f"tattle ({chosen['trigger_kind']}): {chosen['title']} ({' / '.join(TATTLE_OWNER_CHOICES)})",
                    kind="decision", level="need", idem=f"decision:{did}", project=project,
                )
            except Exception:
                pass
        _log_event(
            store, project, chosen["division"], tid, "tattle_emit", "", "OPEN", "system",
            {"trigger_kind": chosen["trigger_kind"], "fingerprint": chosen["fingerprint"],
             "decision_id": did, "advisory_id": chosen.get("advisory_id") or "",
             "side_effects": TATTLE_NO_SIDE_EFFECTS},
        )
        row = store.one("SELECT * FROM league_tattles WHERE id=?", (tid,))
    base_out["emitted"] = [_tattle_view(row)]
    base_out["open_count"] = open_count + 1
    return base_out


def is_tattle_decision(store, decision_id):
    """True when `decision_id` is linked to an owner-only `league_tattles` attention ping."""
    if not decision_id:
        return False
    try:
        ensure_schema(store)
        return bool(store.one("SELECT 1 n FROM league_tattles WHERE decision_id=? LIMIT 1", (decision_id,)))
    except Exception:
        return False


def resolve_tattle_by_decision(store, decision_id, choice, *, note="", by="owner", defer_hours=None):
    """Sync owner's non-destructive inbox choice (`review` / `keep` / `defer` / dismiss) onto `league_tattles`."""
    if not decision_id:
        return None
    ensure_schema(store)
    raw = str(choice or "").strip().lower()
    if raw.startswith("review") or raw == "1":
        st, norm = "REVIEW", "review"
    elif raw.startswith("keep") or raw == "2":
        st, norm = "KEEP", "keep"
    elif raw.startswith("defer") or raw == "3":
        st, norm = "DEFER", "defer"
    elif "ignor" in raw:
        st, norm = "IGNORED", "ignored"
    elif "dismiss" in raw or "cancel" in raw or "expir" in raw:
        st, norm = "DISMISSED", "dismissed"
    else:
        st, norm = "REVIEW", raw[:40] or "review"

    ts = now()
    cool_until = ""
    if st == "DEFER":
        dh = float(TATTLE_HELPER_DEFAULTS["tattle_defer_cooldown_hours"] if defer_hours is None else defer_hours)
        cool_until = iso_from_epoch(time.time() + max(1.0, min(dh, 720.0)) * 3600.0)
    clean_note = " ".join(str(note or "").split()).strip()[:400]
    with _LOCK:
        row = store.one("SELECT * FROM league_tattles WHERE decision_id=? LIMIT 1", (decision_id,))
        if not row:
            return None
        prev = row["status"]
        store.x(
            "UPDATE league_tattles SET status=?, owner_choice=?, owner_note=?, decided_by=?, decided_at=?, "
            "cooldown_until=?, updated_at=? WHERE id=?",
            (st, norm, clean_note, by or "owner", ts, cool_until, ts, row["id"]),
        )
        _log_event(
            store, row["project"], row["division"], row["id"], "tattle_owner_decision", prev, st, by or "owner",
            {"choice": norm, "decision_id": decision_id, "cooldown_until": cool_until,
             "side_effects": TATTLE_NO_SIDE_EFFECTS},
        )
        updated = store.one("SELECT * FROM league_tattles WHERE id=?", (row["id"],))
    return _tattle_view(updated)


def decide_tattle(hub, project, tattle_id, b=None, *, by="owner"):
    """Owner-only non-destructive resolution (`review` / `keep` / `defer`) of a tattle incident + linked inbox decision."""
    store = hub.s
    ensure_schema(store)
    b = b or {}
    raw_choice = str(b.get("choice") or b.get("answer") or "").strip().lower()
    if raw_choice not in TATTLE_OWNER_CHOICES:
        raise ValueError(f"choice must be one of {TATTLE_OWNER_CHOICES} (got {raw_choice!r})")
    note = " ".join(str(b.get("note") or b.get("reason") or "").split()).strip()[:400]
    defer_h = _norm_float(b.get("defer_hours") if "defer_hours" in b else b.get("hours"), "defer_hours")
    if defer_h is not None and not (1.0 <= defer_h <= 720.0):
        raise ValueError("defer_hours must be 1..720")

    row = store.one(
        "SELECT * FROM league_tattles WHERE project=? AND (id=? OR decision_id=?) LIMIT 1",
        (project, str(tattle_id or "").strip(), str(tattle_id or "").strip()),
    )
    if not row:
        raise LookupError(f"unknown league tattle {tattle_id!r} on project {project!r}")

    did = row.get("decision_id") or ""
    ts = now()
    if did:
        dec = store.decision(did)
        if dec and dec.get("state") == "open":
            with store.tx():
                store.x(
                    "UPDATE decisions SET state='answered', answer=?, answered_at=?, answered_by=? "
                    "WHERE id=? AND state='open'",
                    (raw_choice, ts, by or "owner", did),
                )
                if hasattr(hub, "ack"):
                    hub.ack(where="idem=?", args=(f"decision:{did}",), actor="system")
            if hasattr(hub, "wake_decisions"):
                hub.wake_decisions()

    res = resolve_tattle_by_decision(store, did or row["id"], raw_choice, note=note, by=by, defer_hours=defer_h)
    if res is None:
        # Fallback if a tattle row had no linked decision_id
        st = raw_choice.upper()
        cool_until = iso_from_epoch(time.time() + (defer_h or TATTLE_HELPER_DEFAULTS["tattle_defer_cooldown_hours"]) * 3600.0) if st == "DEFER" else ""
        store.x(
            "UPDATE league_tattles SET status=?, owner_choice=?, owner_note=?, decided_by=?, decided_at=?, "
            "cooldown_until=?, updated_at=? WHERE id=?",
            (st, raw_choice, note, by or "owner", ts, cool_until, ts, row["id"]),
        )
        res = _tattle_view(store.one("SELECT * FROM league_tattles WHERE id=?", (row["id"],)))
    return {**res, "side_effects": dict(TATTLE_NO_SIDE_EFFECTS)}


def list_tattles(store, project, *, include_all=False, limit=20):
    """Read-only inspect view of project-scoped owner tattle config, helper defaults, boundaries, and incidents."""
    ensure_schema(store)
    cfg = get_loop_config(store, project)
    tcfg = _tattle_config_summary(cfg)
    open_rows = _reconcile_tattle_decisions(store, project, dry_run=True)
    open_ids = {r["id"] for r in open_rows}
    now_ep = time.time()
    last_row = store.one("SELECT MAX(created_at) AS ts FROM league_tattles WHERE project=?", (project,))
    last_ep = epoch(last_row["ts"]) if (last_row and last_row.get("ts")) else None
    cool_m = float(tcfg["tattle_cooldown_minutes"])
    cool_rem = 0.0
    if last_ep is not None and (now_ep - last_ep) < cool_m * 60.0:
        cool_rem = round((cool_m * 60.0 - (now_ep - last_ep)) / 60.0, 2)

    lim = max(1, min(int(limit or 20), 100))
    if include_all:
        rows = store.q(
            "SELECT * FROM league_tattles WHERE project=? ORDER BY created_at DESC LIMIT ?",
            (project, lim),
        )
    else:
        rows = [r for r in open_rows[:lim]]
    return {
        "schema": TATTLE_SCHEMA,
        "project": project,
        "tattle_enabled": bool(tcfg["tattle_enabled"]),
        "config": tcfg,
        "helper_defaults": dict(TATTLE_HELPER_DEFAULTS),
        "boundaries": dict(TATTLE_BOUNDARIES),
        "open_count": len(open_ids),
        "max_active": int(tcfg["tattle_max_active"]),
        "cooldown_active": cool_rem > 0.0,
        "cooldown_remaining_minutes": cool_rem,
        "tattles": [_tattle_view(r) for r in rows],
    }


def _project_lead_for_poke(hub, project):
    """Return a live, unpaused, non-exhausted lead agent id for `project`, or None."""
    try:
        lead_id = hub.lead_of(project)
    except Exception:
        lead_id = None
    if not lead_id or lead_id in ("owner", "system"):
        return None
    ag = hub.s.agent(lead_id)
    if not ag or ag.get("gone") or ag.get("paused") or ag.get("provider") == "shell":
        return None
    if hasattr(hub, "agent_exhausted") and hub.agent_exhausted(ag):
        return None
    from . import inbox
    if inbox.dispatch_paused(hub.s, project=project, agent=lead_id):
        return None
    return lead_id


def build_digest(store, project, *, since_minutes=None, mark_sent=False, hub=None):
    """Build a compact <=5-line Digest Primer of completed work, best metrics, closeouts, and anomalies."""
    ensure_schema(store)
    cfg = get_loop_config(store, project)
    now_s = time.time()
    if since_minutes is not None:
        win_m = max(1.0, float(since_minutes))
        since_ts = iso_from_epoch(now_s - win_m * 60.0)
    elif cfg.get("last_digest_at"):
        since_ts = cfg["last_digest_at"]
        since_ep = epoch(since_ts) or (now_s - 3600.0)
        win_m = max(1.0, (now_s - since_ep) / 60.0)
    else:
        win_m = max(30.0, float(cfg.get("digest_minutes") or 60.0))
        since_ts = iso_from_epoch(now_s - win_m * 60.0)

    fin_ok = int(store.one(
        "SELECT COUNT(*) n FROM jobs WHERE project=? AND state IN ('done','finished') "
        "AND COALESCE(exit_code,0)=0 AND COALESCE(finished_at,created_at)>=?",
        (project, since_ts),
    )["n"])
    fin_fail = int(store.one(
        "SELECT COUNT(*) n FROM jobs WHERE project=? AND (state IN ('failed','timeout') OR COALESCE(exit_code,0)!=0) "
        "AND state NOT IN ('running','queued') AND COALESCE(finished_at,created_at)>=?",
        (project, since_ts),
    )["n"])
    j_run = int(store.one("SELECT COUNT(*) n FROM jobs WHERE project=? AND state='running'", (project,))["n"])
    j_q = int(store.one("SELECT COUNT(*) n FROM jobs WHERE project=? AND state='queued'", (project,))["n"])
    c_done = int(store.one(
        "SELECT COUNT(*) n FROM chain_tasks WHERE project=? AND state='done' AND COALESCE(finished_at,updated_at)>=?",
        (project, since_ts),
    )["n"])
    c_run = int(store.one("SELECT COUNT(*) n FROM chain_tasks WHERE project=? AND state='running'", (project,))["n"])
    c_q = int(store.one("SELECT COUNT(*) n FROM chain_tasks WHERE project=? AND state='queued'", (project,))["n"])

    # Best recent metrics / champions landed in window
    recent_ents = store.q(
        "SELECT e.division, e.name, e.primary_value, e.is_champion, e.belnap, d.direction "
        "FROM league_entries e LEFT JOIN league_divisions d ON d.project=e.project AND d.slug=e.division "
        "WHERE e.project=? AND e.primary_value IS NOT NULL AND e.updated_at>=? ORDER BY e.updated_at DESC LIMIT 80",
        (project, since_ts),
    )
    best_by_div = {}
    for e in recent_ents:
        dv = e["division"]
        val = float(e["primary_value"])
        d_dir = (e.get("direction") or "min").lower()
        cur = best_by_div.get(dv)
        better = (cur is None) or ((val < cur["value"]) if d_dir == "min" else (val > cur["value"]))
        if better:
            best_by_div[dv] = {"division": dv, "name": e["name"], "value": val, "champ": bool(e["is_champion"]), "state": e["belnap"]}
    best_list = list(best_by_div.values())[:3]
    best_s = "; ".join(
        f"{x['division']}={x['name']}({x['value']:g}{'*CHAMP' if x['champ'] else ''})"
        for x in best_list
    ) or "none in window"

    pend = pending_closeouts(store, project, hours=48, limit=25)
    auto_closed = int(store.one(
        "SELECT COUNT(*) n FROM league_job_closeouts WHERE project=? AND closed_at>=?",
        (project, since_ts),
    )["n"])
    eta_n = int(store.one(
        "SELECT COUNT(*) n FROM jobs WHERE project=? AND COALESCE(eta_alerted_at,'')>=?",
        (project, since_ts),
    )["n"])
    frx_n = int(store.one(
        "SELECT COUNT(*) n FROM jobs WHERE project=? AND COALESCE(fail_regex_alerted_at,'')>=?",
        (project, since_ts),
    )["n"])
    sutton_n = int(store.one(
        "SELECT COUNT(*) n FROM league_pokes WHERE project=? AND kind='SUTTON_BOUND_ESCALATE' AND acked_at=''",
        (project,),
    )["n"])
    persisted_n = int(store.one(
        "SELECT COUNT(*) n FROM league_pokes WHERE project=? AND delivered_at='persisted' AND created_at>=?",
        (project, since_ts),
    )["n"])
    cst = _fleet_checkin_state(store, project, cfg, hub=hub)
    idle_vast_n = len(cst.get("vast_low_util") or ())
    adv_st = list_advisories(store, project, limit=ADVISORY_MAX_SURFACED)
    adv_open_n = adv_st["open_total"]

    lines = [
        f"[SB DIGEST {project} | {int(round(win_m))}m] done={fin_ok} fail={fin_fail} run={j_run} q={j_q} | chains done={c_done} run={c_run} q={c_q}",
        f"best: {best_s[:220]}",
        f"closeouts: pending={pend['count']} auto_closed={auto_closed} | advisories_open={adv_open_n} | signal_only={'on' if cfg.get('signal_only_inbox') else 'off'} persisted_chatter={persisted_n}",
        f"anomalies: fail={fin_fail} eta={eta_n} subarm_rx={frx_n} sutton_unacked={sutton_n} idle_vast={idle_vast_n}",
    ]
    if pend["count"] > 0 or fin_fail > 0 or eta_n > 0 or frx_n > 0 or idle_vast_n > 0:
        lines.append("drill-down: sb league pending | sb league poker | sb league advisory | sb jobs | sb digest --json")
    elif adv_open_n > 0:
        adv_s = "; ".join(f"{a['id']}[{a['category']}]: {a['title'][:55]}" for a in adv_st["advisories"][:2])
        lines.append(f"advisories (1-2 opt, no auto-launch): {adv_s} (sb league advisory)")

    ts = now()
    if mark_sent and cfg.get("configured"):
        store.x("UPDATE league_loop_config SET last_digest_at=? WHERE project=?", (ts, project))

    return {
        "project": project,
        "since": since_ts,
        "window_minutes": round(win_m, 1),
        "signal_only_inbox": bool(cfg.get("signal_only_inbox")),
        "digest_minutes": float(cfg.get("digest_minutes") or 0.0),
        "counts": {
            "jobs_done": fin_ok, "jobs_fail": fin_fail, "jobs_running": j_run, "jobs_queued": j_q,
            "chains_done": c_done, "chains_running": c_run, "chains_queued": c_q,
            "pending_closeouts": pend["count"], "auto_closed": auto_closed,
            "advisories_open": adv_open_n,
            "eta_breaches": eta_n, "fail_regex_breaches": frx_n,
            "sutton_unacked": sutton_n, "idle_vast": idle_vast_n,
            "persisted_chatter": persisted_n,
        },
        "best": best_list,
        "advisories": adv_st["advisories"],
        "activity": (fin_ok + fin_fail + j_run + c_done + eta_n + frx_n + idle_vast_n + persisted_n),
        "lines": lines,
        "text": "\n".join(lines),
    }


def deliver_pending_pokes(hub, *, project=None, dry_run=False):
    """Deliver actionable unsent `league_pokes` rows (persisting routine chatter without push under signal_only_inbox)."""
    ensure_schema(hub.s)
    sql = "SELECT * FROM league_pokes WHERE delivered_at=''"
    params = []
    if project:
        sql += " AND project=?"
        params.append(project)
    sql += " ORDER BY created_at ASC LIMIT 30"
    pending = hub.s.q(sql, params)
    delivered = []
    sig_cache = {}
    for row in pending:
        proj = row["project"]
        if proj not in sig_cache:
            sig_cache[proj] = is_signal_only(hub.s, proj)
        sig_only = sig_cache[proj]
        kind = row["kind"]
        sev = (row.get("severity") or "info").lower()
        detail = _json_loads(row.get("detail_json"), {})
        # Signal-Only Inbox mode: persist 100% of routine telemetry in league_pokes, push ONLY actionable signal!
        persist_only = False
        if sig_only:
            if kind == "FLEET_15M_CHECKIN" and sev != "action":
                persist_only = True
            elif kind == "JOB_DONE" and detail.get("state") in ("done", "finished") and detail.get("exit_code") in (0, None):
                persist_only = True
            elif kind == "CORRIDOR_CHECK" and detail.get("unchanged"):
                persist_only = True
        if persist_only:
            if not dry_run:
                hub.s.x("UPDATE league_pokes SET delivered_at='persisted' WHERE id=?", (row["id"],))
            continue
        lead_id = _project_lead_for_poke(hub, proj)
        if not lead_id:
            continue
        # Don't stack stale-slot or routine check-in pokes while another league-poke is still queued/delivering;
        # ALWAYS deliver action-severity anomaly alerts (e.g. true idle Vast <5% >=15m) immediately!
        if kind == "STALE_HIGH_LEVERAGE" or (kind == "FLEET_15M_CHECKIN" and sev != "action"):
            waiting = hub.s.one(
                "SELECT 1 n FROM messages WHERE to_agent=? AND state IN ('queued','pending','delivering') "
                "AND (client_idem LIKE 'league-poke:%' OR idem LIKE '%league-poke:%') LIMIT 1",
                (lead_id,),
            )
            if waiting:
                continue
        if dry_run:
            delivered.append({"poke_id": row["id"], "project": proj, "kind": kind,
                              "target_agent": lead_id, "notify_owner": bool(row["notify_owner"]), "dry_run": True})
            continue
        ts = now()
        try:
            hub.s.enqueue(lead_id, row["summary"], frm="system", idem=f"league-poke:{row['id']}")
        except Exception:
            continue
        owner_notified = False
        if row.get("notify_owner") and hasattr(hub, "notify"):
            try:
                hub.notify(
                    lead_id, row["summary"], kind="notify", level="info",
                    idem=f"league-sutton:{row['id']}", project=proj,
                )
                owner_notified = True
            except Exception:
                pass
        hub.s.x("UPDATE league_pokes SET delivered_at=?, target_agent=? WHERE id=?", (ts, lead_id, row["id"]))
        delivered.append({
            "poke_id": row["id"], "project": proj, "kind": kind,
            "target_agent": lead_id, "owner_notified": owner_notified,
        })
    return delivered


def tick(hub, *, project=None, dry_run=False):
    """Deterministic Host Poker reconciler (runs on `hub.fleet_tick()`).

    Monitors closed-game league projects and pokes the project lead on:
    (1) watched prerequisite job completion or newly finished unlogged non-chain jobs,
    (2) consecutive job-failure Sutton/Monkey-Bound streaks,
    (3) idle/stale high-leverage bracket or `rho(x)` pocket divisions, and
    (4) real-time RATCHET_CROSS / SEAM_PLANK_CLIFF / SUTTON_BOUND_ESCALATE pokes recorded in `league_pokes`.
    """
    ensure_schema(hub.s)
    if project:
        cfgs = [get_loop_config(hub.s, project)]
        cfgs = [c for c in cfgs if c["configured"] and c["enabled"] and c["poker_enabled"]]
    else:
        rows = hub.s.q("SELECT * FROM league_loop_config WHERE enabled=1 AND poker_enabled=1")
        cfgs = [_loop_config_view(r, r["project"]) for r in rows]

    created = []
    native_produced = []
    tattle_results = []
    for cfg in cfgs:
        proj = cfg["project"]
        cool_m = float(cfg.get("poker_cooldown_minutes") or 30.0)
        sutton_n = int(cfg.get("sutton_plateau_runs") or 2)
        since_cfg = cfg.get("updated_at") or ""

        # (A) Explicit prerequisite job watches
        watched_fired_jids = set()
        watches = hub.s.q(
            "SELECT * FROM league_poker_watches WHERE project=? AND fired_at='' ORDER BY created_at ASC",
            (proj,),
        )
        for w in watches:
            j = hub.s.one("SELECT id, name, state, exit_code, host, reason FROM jobs WHERE id=?", (w["job_id"],))
            if not j or j["state"] not in ("done", "finished", "failed", "timeout", "stopped"):
                continue
            watched_fired_jids.add(j["id"])
            if not dry_run:
                hub.s.x("UPDATE league_poker_watches SET fired_at=? WHERE id=?", (now(), w["id"]))
            nxt_s = f" Next: {w['next_action']}" if w.get("next_action") else ""
            ec_s = f" exit={j['exit_code']}" if j.get("exit_code") is not None else ""
            vscope = w.get("verification_scope") or "general"
            if vscope == "parity_only":
                scope_s = " [SCOPE=PARITY_ONLY: correctness/roundtrip parity check — NOT a priced-win promotion]"
                tail_s = "Record correctness parity only; do NOT promote as priced champion without priced delta receipt."
            elif vscope == "priced_promotion":
                scope_s = " [SCOPE=PRICED_PROMOTION: requires verified raw + priced delta & receipt before [T:CHAMP]]"
                tail_s = "Log priced receipt/nogood in `sb league` and verify parity + priced delta before promotion."
            else:
                scope_s = ""
                tail_s = "Log receipt/nogood in `sb league` and advance loop."
            summary = (
                f"[LEAGUE HOST POKE: PREREQ_DONE] {proj}/{w['division']}: watched prereq {j['id']} "
                f"({j['name']} on {j.get('host') or '-'}) -> {j['state']}{ec_s}.{scope_s}{nxt_s} {tail_s}"
            )
            pk = _enqueue_poke(
                hub.s, proj, division=w["division"], kind="PREREQ_DONE",
                poke_key=f"prereq:{w['id']}:{j['id']}",
                summary=summary, severity="action",
                detail={"watch_id": w["id"], "job_id": j["id"], "state": j["state"],
                        "exit_code": j.get("exit_code"), "verification_scope": vscope,
                        "next_action": w.get("next_action") or ""},
                dry_run=dry_run,
            )
            if pk:
                created.append(pk)

        # (B) Newly finished unlogged non-chain jobs (after poker config activation, within 2h)
        since_2h = iso_from_epoch(time.time() - 7200.0)
        floor_ts = max(since_2h, since_cfg) if since_cfg else since_2h
        fin_jobs = hub.s.q(
            "SELECT j.id, j.name, j.state, j.exit_code, j.host, j.finished_at, j.reason "
            "FROM jobs j WHERE j.project=? AND j.state IN ('done','finished','failed','timeout') "
            "AND COALESCE(j.agent, '') != 'sb-local-checks' "
            "AND COALESCE(j.finished_at, j.created_at) >= ? "
            "AND NOT EXISTS (SELECT 1 FROM chain_tasks c WHERE c.job_id = j.id) "
            "AND NOT EXISTS (SELECT 1 FROM league_poker_watches w WHERE w.project = j.project AND w.job_id = j.id) "
            "ORDER BY COALESCE(j.finished_at, j.created_at) DESC LIMIT 10",
            (proj, floor_ts),
        )
        for j in fin_jobs:
            jid = j["id"]
            if jid in watched_fired_jids or is_job_logged(hub.s, proj, jid):
                continue
            ok_exit = (j["state"] in ("done", "finished") and j.get("exit_code") in (0, None))
            cmd_hint = (
                f"`sb league add <division> {j['name']} --state T --job {jid} [--dispatch-bird]`"
                if ok_exit else
                f"`sb league nogood add <division> \"<reason>\" --evidence {jid}`"
            )
            summary = (
                f"[LEAGUE HOST POKE: JOB_DONE] {proj}: {jid} ({j['name']} on {j.get('host') or '-'}) "
                f"ended {j['state']} (exit={j.get('exit_code')}). Close out via {cmd_hint} "
                f"or `sb league closeout {jid} --status skipped`."
            )
            pk = _enqueue_poke(
                hub.s, proj, division="*", kind="JOB_DONE",
                poke_key=f"jobdone:{jid}",
                summary=summary, severity="info",
                detail={"job_id": jid, "name": j["name"], "state": j["state"], "exit_code": j.get("exit_code")},
                dry_run=dry_run,
            )
            if pk:
                created.append(pk)

        # (C) Job-level consecutive failure Sutton/Monkey-Bound escalation (once until cleared/acked!)
        if since_cfg:
            has_unacked_job_sutton = bool(hub.s.one(
                "SELECT 1 n FROM league_pokes WHERE project=? AND division='*' AND kind='SUTTON_BOUND_ESCALATE' AND acked_at='' LIMIT 1",
                (proj,),
            ))
            recent_j = [] if has_unacked_job_sutton else hub.s.q(
                "SELECT id, name, state, exit_code, host, finished_at FROM jobs "
                "WHERE project=? AND state IN ('done','finished','failed','timeout') "
                "AND COALESCE(agent, '') != 'sb-local-checks' "
                "AND COALESCE(finished_at, created_at) >= ? "
                "ORDER BY COALESCE(finished_at, created_at) DESC LIMIT ?",
                (proj, since_cfg, sutton_n),
            )
            if len(recent_j) >= sutton_n and all(
                (r["state"] in ("failed", "timeout") or (r.get("exit_code") not in (0, None)))
                for r in recent_j
            ):
                newest_jid = recent_j[0]["id"]
                f_names = ", ".join(f"{r['name']}({r['id']})" for r in recent_j[:4])
                open_hl = [d["slug"] for d in _active_high_leverage_divisions(hub.s, proj, cfg) if d["empty"]]
                summary = (
                    f"[SUTTON_BOUND_ESCALATE] {proj}: {len(recent_j)} consecutive failed jobs ({f_names}) "
                    f"with zero intervening wins. Pause blind retries and collaborate with owner on the next "
                    f"high-value target for FieldEffect/CantorianGym (open pockets: {', '.join(open_hl[:4]) or 'none'})."
                )
                pk = _enqueue_poke(
                    hub.s, proj, division="*", kind="SUTTON_BOUND_ESCALATE",
                    poke_key=f"sutton_jobs:{newest_jid}",
                    summary=summary, severity="escalate",
                    notify_owner=bool(cfg.get("notify_owner_on_sutton", True)),
                    cooldown_minutes=max(cool_m, 60.0),
                    detail={"failed_jobs": [r["id"] for r in recent_j], "open_high_leverage": open_hl},
                    dry_run=dry_run,
                )
                if pk:
                    created.append(pk)

        # (D) Stale / idle high-leverage bracket or rho(x) pocket divisions
        stale = _stale_high_leverage_slots(hub.s, proj, cfg, hub=hub)
        if stale:
            slot_str = ", ".join(
                f"{s['slug']}({'EMPTY' if s['empty'] else 'stale'}, {s['idle_minutes']:.0f}m idle)"
                for s in stale[:4]
            )
            pend_n = pending_closeouts(hub.s, proj, hours=48, limit=10)["count"]
            rule_s = f" Rule: {cfg['fast_lane_rule'][:160]}" if cfg.get("fast_lane_rule") else ""
            pend_s = f" Unlogged jobs={pend_n} (`sb league pending`)." if pend_n else ""
            summary = (
                f"[LEAGUE HOST POKE: STALE_HIGH_LEVERAGE] {proj}: idle/stale target(s) [{slot_str}] "
                f"with no covering active job.{pend_s}{rule_s} Advance next closed-game pocket or watch prereq via `sb league poker watch`."
            )
            pk = _enqueue_poke(
                hub.s, proj, division=stale[0]["slug"], kind="STALE_HIGH_LEVERAGE",
                poke_key=f"stale:{proj}",
                summary=summary, severity="info",
                cooldown_minutes=cool_m,
                detail={"stale_slots": stale, "pending_closeouts": pend_n},
                dry_run=dry_run,
            )
            if pk:
                created.append(pk)

        # (E0) Native bounded advisory producer (cap=2, exact receipts/watches only, zero execution/pings/new timers)
        nprod = produce_native_advisories(hub.s, proj, dry_run=dry_run)
        if nprod.get("candidates") or nprod.get("emitted"):
            native_produced.append(nprod)

        # (E1) #1801 Opt-in owner-only attention escalation ("tattle" ping) on exceptional structured evidence
        if cfg.get("tattle_enabled"):
            tres = evaluate_owner_tattles(hub, proj, dry_run=dry_run)
            if tres.get("emitted") or tres.get("candidates"):
                tattle_results.append(tres)

        # (E) M92: Relational telescoping controller step + periodic 2h [CORRIDOR_CHECK] & [NOAH_ARK_DISPATCH]
        tv = _telescope_view(cfg)
        if cfg.get("env_mode") in ("closed", "high_info"):
            if cfg.get("telescope_enabled", True):
                tv = _step_telescope_locked(hub.s, proj, trigger="tick", force=False, dry_run=dry_run)
                if not dry_run:
                    cfg = get_loop_config(hub.s, proj)
            tel_s = f" tel={tv['window_pct']:.2f}%({tv['regime']},scale={tv['scale']:.2f}x)" if tv["enabled"] else ""
            cev = _corridor_eval(hub.s, proj, cfg)
            if cev.get("configured"):
                check_m = float(cev.get("check_interval_minutes") or 120.0)
                pkts = list_pockets(hub.s, proj)
                unp_n = pkts["unported_count"]
                now_s = f"{cev['current_value']:g} ({cev['current_entry_name']})" if cev.get("current_value") is not None else "none"
                anc_s = f" anchor={cev['ratchet_anchor']:g}" if cev.get("ratchet_anchor") is not None else ""
                unp_s = f" UNPORTED_CARRYOVER={unp_n}!" if unp_n else f" active_pockets={pkts['active_count']}"
                corridor_sig = f"{cev.get('band')}|{cev.get('current_value')}|{unp_n}"
                corridor_unchanged = bool(cfg.get("last_corridor_sig") and cfg.get("last_corridor_sig") == corridor_sig)
                summary = (
                    f"[CORRIDOR_CHECK] {proj} ({cfg['env_mode']}, {cev['horizon_hours']:g}h horizon{tel_s}): "
                    f"L={cev.get('L')} M={cev.get('M')} H={cev.get('H')} | verified={now_s} [{cev['band']}]{anc_s}.{unp_s} "
                    f"Steer: {cev['steering']}"
                )
                pk = _enqueue_poke(
                    hub.s, proj, division=cev.get("division") or "*", kind="CORRIDOR_CHECK",
                    poke_key=f"corridor:{proj}",
                    summary=summary, severity="action" if cev["band"] == "BELOW_L" else "info",
                    cooldown_minutes=check_m,
                    detail={"corridor": cev, "telescope": tv, "unported_carryover": unp_n,
                            "active_pockets": pkts["active_count"], "unchanged": corridor_unchanged},
                    dry_run=dry_run,
                )
                if pk:
                    created.append(pk)
                    if not dry_run and not corridor_unchanged:
                        hub.s.x("UPDATE league_loop_config SET last_corridor_sig=? WHERE project=?", (corridor_sig, proj))

            # (F) Titrated [NOAH_ARK_DISPATCH] 2-bird poke (Raven + Dove): 3h high-signal -> 1-1.5h valley/eta_hyp<0.50
            if cfg.get("noah_ark_enabled", True):
                npk, _nsched = _build_noah_ark_poke(hub.s, proj, cfg, dry_run=dry_run)
                if npk:
                    created.append(npk)

        # (G) Host-maintained periodic fleet health & min-cycle data check-in (--checkin-min, default off=0)
        checkin_m = float(cfg.get("checkin_minutes") or 0.0)
        if checkin_m > 0.0:
            cst = _fleet_checkin_state(hub.s, proj, cfg, hub=hub)
            if cst["active_runs"] > 0:
                vast_s = f" vast={cst['vast_active']}" if cst["vast_active"] else ""
                low_s = f" LOW_UTIL_VAST=[{','.join(cst['vast_low_util'][:4])}]!" if cst["vast_low_util"] else ""
                csum = cst.get("colab") or {}
                colab_s = ""
                colab_alert = False
                if csum.get("profiles"):
                    c_assign = int(csum.get("active_assignments") or 0)
                    c_bal = float(csum.get("balance_cu") or 0.0)
                    c_rate = float(csum.get("usage_rate_hr") or 0.0)
                    c_orph = int(csum.get("orphan_count") or 0)
                    c_un = csum.get("unused_expiring") or []
                    c_exp = csum.get("expiring_soon") or []
                    if c_assign > 0 or c_orph > 0 or c_un or c_exp:
                        colab_s = f" colab={c_assign}({c_bal:.0f}CU,{c_rate:.2f}/h)"
                        if c_orph > 0:
                            colab_s += f" COLAB_ORPHANS={c_orph}!"
                            colab_alert = True
                        if c_un:
                            colab_s += f" COLAB_UNUSED=[{','.join(c_un[:4])}]!"
                            colab_alert = True
                        if c_exp:
                            colab_s += f" COLAB_EXPIRING=[{','.join(c_exp[:4])}]!"
                samp_s = f" active=[{', '.join(cst['sample_running'])}]" if cst["sample_running"] else ""
                pend_n = pending_closeouts(hub.s, proj, hours=48, limit=10)["count"]
                pend_s = f" unlogged={pend_n}" if pend_n else ""
                tel_chk = f" tel={tv['window_pct']:.2f}%({tv['regime']},scale={tv['scale']:.2f}x)" if tv["enabled"] else ""
                adv_txt, adv_refs = _format_advisory_poke_lines(hub.s, proj)
                summary = (
                    f"[FLEET_15M_CHECKIN] {proj} ({checkin_m:g}m host check-in{tel_chk}): "
                    f"jobs_run={cst['running_jobs']} jobs_q={cst['queued_jobs']} "
                    f"chains_run={cst['running_chains']} chains_q={cst['queued_chains']}{vast_s}{low_s}{colab_s}{samp_s}{pend_s}. "
                    f"Pull min-cycle metrics, verify no hung/broken/suboptimal run, and log receipts in `sb league`.{adv_txt}"
                )
                pk = _enqueue_poke(
                    hub.s, proj, division="*", kind="FLEET_15M_CHECKIN",
                    poke_key=f"checkin:{proj}",
                    summary=summary, severity="action" if (cst["vast_low_util"] or colab_alert) else "info",
                    cooldown_minutes=checkin_m,
                    detail={**cst, "telescope": tv, "advisories": adv_refs},
                    dry_run=dry_run,
                )
                if pk:
                    created.append(pk)

        # (H) Periodic Compact <=5-Line Digest Primer (--digest-min M, default off=0)
        dig_m = float(cfg.get("digest_minutes") or 0.0)
        if dig_m > 0.0:
            last_dig_ep = epoch(cfg.get("last_digest_at")) or 0.0
            if not last_dig_ep or (time.time() - last_dig_ep) >= dig_m * 60.0:
                dig = build_digest(hub.s, proj, mark_sent=False, hub=hub)
                if dig["activity"] > 0:
                    pk = _enqueue_poke(
                        hub.s, proj, division="*", kind="DIGEST_PRIMER",
                        poke_key=f"digest:{proj}",
                        summary=dig["text"], severity="info",
                        cooldown_minutes=dig_m,
                        detail=dig["counts"],
                        dry_run=dry_run,
                    )
                    if pk:
                        created.append(pk)
                        if not dry_run:
                            hub.s.x("UPDATE league_loop_config SET last_digest_at=? WHERE project=?", (now(), proj))

    delivered = deliver_pending_pokes(hub, project=project, dry_run=dry_run)
    blind_res = None
    try:
        from . import blind_review as _br
        blind_res = _br.tick(hub, project=project, dry_run=dry_run)
    except Exception:
        blind_res = None
    radio_res = None
    try:
        from . import shape_radio as _sr
        radio_res = _sr.tick(hub, project=project, dry_run=dry_run)
    except Exception:
        radio_res = None
    oi_res = None
    try:
        from . import obs_indist as _oi
        oi_res = _oi.tick(hub, project=project, dry_run=dry_run)
    except Exception:
        oi_res = None
    index_sync = None
    if not dry_run:
        try:
            index_sync = sync_indexes(hub.s, hub=hub, project=project)
        except Exception:
            index_sync = None
    out = {"created": created, "delivered": delivered, "native_advisories": native_produced, "tattles": tattle_results, "dry_run": bool(dry_run)}
    if blind_res is not None:
        out["blind_review"] = blind_res
    if radio_res is not None:
        out["shape_radio"] = radio_res
    if oi_res is not None:
        out["obs_indist"] = oi_res
    if index_sync is not None:
        out["index_sync"] = index_sync
    return out


# ---------- Deterministic Map of Maps / Index of Indexes (SQLite + atomic JSON export) ----------
_INDEX_VOLATILE_KEYS = {"generated_at", "content_sha256", "minutes_until_next", "idle_minutes", "last_poll_at", "index_path", "index_sha256", "revision", "prev_sha256", "telescope_updated_at"}


def _strip_volatile(obj):
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if k not in _INDEX_VOLATILE_KEYS}
    if isinstance(obj, list):
        return [_strip_volatile(x) for x in obj]
    return obj


def _canonical_sha256(doc):
    blob = json.dumps(_strip_volatile(doc), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _atomic_write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _index_dir(store):
    sd = getattr(store, "state_dir", None)
    if not sd:
        return None
    return os.path.join(sd, "league_index")


def _league_projects(store):
    """Return sorted list of all project IDs that have any league state (divisions, loop config, pockets, nogoods)."""
    ensure_schema(store)
    found = set()
    for sql in (
        "SELECT DISTINCT project FROM league_divisions WHERE project<>''",
        "SELECT DISTINCT project FROM league_loop_config WHERE project<>''",
        "SELECT DISTINCT project FROM league_pockets WHERE project<>''",
        "SELECT DISTINCT project FROM league_nogoods WHERE active=1 AND project<>''",
    ):
        for r in store.q(sql):
            if r["project"]:
                found.add(r["project"])
    return sorted(found)


def build_project_index(store, project, *, hub=None, verify_files=False):
    """Build deterministic Map of Maps for one project: divisions, champions, receipts+SHA256, nogoods, pockets, corridor, watches, fleet, Noah Ark."""
    ensure_schema(store)
    v = view(store, project, include_retired_nogoods=False)
    cfg = get_loop_config(store, project)
    cev = _corridor_eval(store, project, cfg)
    pkts_all = list_pockets(store, project, include_closed=True)
    noah = _noah_ark_schedule(store, project, cfg)
    chk = _fleet_checkin_state(store, project, cfg, hub=hub)
    pend = pending_closeouts(store, project, hours=48, limit=25)
    watches = [dict(r) for r in store.q(
        "SELECT id, job_id, division, next_action, created_by, created_at FROM league_poker_watches "
        "WHERE project=? AND fired_at='' ORDER BY created_at ASC",
        (project,),
    )]

    divisions_map = {}
    receipts_index = []
    seen_rcpt = set()

    def _add_receipt(src_kind, div_slug, rec_id, name, state, rp, rsha, jid, aid):
        if not (rp or rsha or jid or aid):
            return
        k = (src_kind, rec_id, rp, rsha, jid, aid)
        if k in seen_rcpt:
            return
        seen_rcpt.add(k)
        item = {
            "source_kind": src_kind, "division": div_slug, "id": rec_id, "name": name, "state": state,
            "receipt_path": rp, "receipt_sha256": rsha, "job_id": jid, "attest_id": aid,
        }
        if verify_files and rp:
            exists = os.path.isfile(rp)
            item["file_present"] = exists
            if exists and rsha:
                actual = _sha256_file(rp)
                item["sha256_verified"] = actual.startswith(rsha)
                item["actual_sha256"] = actual
            elif exists:
                item["sha256_verified"] = None
            else:
                item["sha256_verified"] = False
        receipts_index.append(item)

    for d in v["divisions"]:
        slug = d["slug"]
        pm = (d.get("metadata") or {}).get("poker") or {}
        ch = d.get("trusted_champion")
        belnap_counts = {"T": 0, "B": 0, "U": 0, "F": 0}
        entries_compact = []
        for e in d["entries"]:
            belnap_counts[e["belnap"]] = belnap_counts.get(e["belnap"], 0) + 1
            entries_compact.append({
                "id": e["id"], "name": e["name"], "belnap": e["belnap"], "display_state": e["display_state"],
                "is_champion": e["is_champion"], "primary_value": e["primary_value"],
                "delta_vs_champion": e["delta_vs_champion"], "regime": e["regime"],
                "receipt_path": e["receipt_path"], "receipt_sha256": e["receipt_sha256"],
                "job_id": e["job_id"], "attest_id": e["attest_id"],
            })
            _add_receipt("entry", slug, e["id"], e["name"], e["display_state"],
                         e["receipt_path"], e["receipt_sha256"], e["job_id"], e["attest_id"])
        divisions_map[slug] = {
            "kind": d["kind"],
            "primary_metric": d["primary_metric"],
            "direction": d["direction"],
            "gate_spec": d["gate_spec"],
            "current_regime": d["current_regime"],
            "empty": d["empty"],
            "belnap_counts": belnap_counts,
            "ratchet_anchor": pm.get("ratchet_anchor"),
            "plateau_streak": int(pm.get("plateau_streak") or 0),
            "trusted_champion": ({
                "id": ch["id"], "name": ch["name"], "value": ch["primary_value"],
                "receipt_path": ch["receipt_path"], "receipt_sha256": ch["receipt_sha256"],
                "job_id": ch["job_id"], "attest_id": ch["attest_id"], "regime": ch["regime"],
            } if ch else None),
            "entries_count": len(entries_compact),
            "entries": entries_compact,
        }

    for p in pkts_all["pockets"]:
        _add_receipt("pocket", p["division"], p["id"], p["name"], p["status"],
                     p["receipt_path"], p["receipt_sha256"], p["job_id"], p["attest_id"])

    # Active fleet nodes for this project
    active_jobs = [dict(r) for r in store.q(
        "SELECT id, name, host, state, gpu_mib, hours, started_at FROM jobs "
        "WHERE project=? AND state IN ('running','queued') ORDER BY (state='running') DESC, created_at ASC LIMIT 40",
        (project,),
    )]
    active_chains = [dict(r) for r in store.q(
        "SELECT id, name, pool, state, priority, job_id FROM chain_tasks "
        "WHERE project=? AND state IN ('running','queued') ORDER BY (state='running') DESC, priority ASC LIMIT 40",
        (project,),
    )]
    vast_nodes = []
    if hub is not None and getattr(hub, "vast", None) is not None:
        try:
            vst = hub.vast.status()
            for s in vst.get("slots") or []:
                if s.get("state") != "empty" and s.get("project") == project:
                    vast_nodes.append({
                        "kind": "owned", "slot": s.get("slot"), "instance_id": s.get("instance_id"),
                        "state": s.get("state"), "num_gpus": s.get("num_gpus"), "gpu_name": s.get("gpu_name"),
                        "dph": s.get("dph"), "task_title": s.get("task_title"),
                    })
            uses_vast = any("vast" in (d or "").lower() for d in (cfg.get("high_leverage_divisions") or ())) or (
                "vast" in (cfg.get("fast_lane_rule") or "").lower()
            )
            if uses_vast:
                for e in vst.get("external_instances") or []:
                    vast_nodes.append({
                        "kind": "external", "instance_id": e.get("id"), "state": e.get("state"),
                        "num_gpus": e.get("num_gpus"), "gpu_name": e.get("gpu_name"),
                        "dph": e.get("dph"), "gpu_util": e.get("gpu_util"), "label": e.get("label"),
                    })
        except Exception:
            pass

    from . import coprocessor_axiom as _cax
    adv_idx = list_advisories(store, project, limit=ADVISORY_MAX_SURFACED)
    doc = {
        "schema": "sb_league_index_v1",
        "project": project,
        "env_mode": cfg["env_mode"],
        "generated_at": now(),
        "loop_config": cfg,
        "coprocessor_axiom_certs": _cax.list_certs(store, project, include_revoked=True),
        "divisions": divisions_map,
        "empty_slots": v["empty_slots"],
        "receipts": receipts_index,
        "nogoods": v["nogoods"],
        "advisories": {
            "open_total": adv_idx["open_total"],
            "surfaced_count": adv_idx["surfaced_count"],
            "accepted_for_review_count": adv_idx["accepted_for_review_count"],
            "deferred_count": adv_idx["deferred_count"],
            "boundaries": dict(ADVISORY_BOUNDARIES),
            "items": adv_idx["advisories"],
        },
        "pockets": {
            "active_count": pkts_all["active_count"],
            "unported_count": pkts_all["unported_count"],
            "closed_count": len(pkts_all["pockets"]) - pkts_all["active_count"] - pkts_all["unported_count"],
            "items": pkts_all["pockets"],
        },
        "corridor": cev,
        "telescope": _telescope_view(cfg),
        "birds": v["birds"],
        "watches": watches,
        "fleet_nodes": {"jobs": active_jobs, "chains": active_chains, "vast": vast_nodes},
        "noah_ark": noah,
        "checkin": chk,
        "pending_closeouts": pend,
        "relations": _build_project_relations(project, v, pkts_all["pockets"]),
    }
    doc["content_sha256"] = _canonical_sha256(doc)
    return doc


_STRUCT_STOP = {"the", "and", "for", "with", "from", "that", "this", "not", "into", "onto", "run", "job", "div", "all", "new", "old", "true", "false", "none", "auto"}


def _struct_tokens(*parts):
    toks = set()
    for p in parts:
        if not p:
            continue
        if isinstance(p, (list, tuple, set)):
            for x in p:
                toks |= _struct_tokens(x)
            continue
        for tok in re.findall(r"[a-z0-9][a-z0-9_.-]{2,}", str(p).lower()):
            if tok not in _STRUCT_STOP:
                toks.add(tok)
            for sub in re.split(r"[_.-]+", tok):
                if len(sub) >= 3 and sub not in _STRUCT_STOP:
                    toks.add(sub)
    return toks


def _build_project_relations(project, view_doc, pockets):
    """Deterministic inverted index of exact hashes, regimes, tags, bases, metrics, and nogood boundaries."""
    by_sha = {}
    by_regime = {}
    by_tag = {}
    by_base = {}
    by_metric = {}

    def _add(m, k, ref):
        if not k:
            return
        lst = m.setdefault(k, [])
        if ref not in lst:
            lst.append(ref)

    for d in view_doc["divisions"]:
        slug = d["slug"]
        dref = f"division:{slug}"
        if d.get("primary_metric"):
            _add(by_metric, d["primary_metric"], dref)
        if d.get("current_regime"):
            reg_b = by_regime.setdefault(d["current_regime"], {"divisions": [], "T": [], "U": [], "B": [], "F": [], "nogoods": []})
            if slug not in reg_b["divisions"]:
                reg_b["divisions"].append(slug)
        for tg in _norm_tags((d.get("metadata") or {}).get("tags")):
            _add(by_tag, tg, dref)
        for e in d["entries"]:
            eref = f"entry:{slug}/{e['id']}:{e['name']}"
            if e.get("receipt_sha256"):
                _add(by_sha, e["receipt_sha256"], eref)
            reg = e.get("regime") or d.get("current_regime") or ""
            if reg:
                reg_b = by_regime.setdefault(reg, {"divisions": [], "T": [], "U": [], "B": [], "F": [], "nogoods": []})
                reg_b.setdefault(e["belnap"], []).append(eref)
            for tg in _norm_tags((e.get("secondary") or {}).get("tags")):
                _add(by_tag, tg, eref)

    for p in pockets:
        pref = f"pocket:{p['division']}/{p['id']}:{p['name']}[{p['status']}]"
        if p.get("receipt_sha256"):
            _add(by_sha, p["receipt_sha256"], pref)
        if p.get("base_ref"):
            _add(by_base, p["base_ref"], pref)
        for tg in _norm_tags(p.get("tags")):
            _add(by_tag, tg, pref)

    nogood_bounds = []
    for n in view_doc["nogoods"]:
        nref = f"nogood:{n['division']}/{n['id']}"
        if n.get("regime_scope"):
            reg_b = by_regime.setdefault(n["regime_scope"], {"divisions": [], "T": [], "U": [], "B": [], "F": [], "nogoods": []})
            reg_b["nogoods"].append(nref)
        nogood_bounds.append({
            "id": n["id"], "division": n["division"], "brine_hard": n["brine_hard"],
            "regime_scope": n["regime_scope"], "match_pattern": n["match_pattern"],
            "rule": n["rule"],
        })

    return {
        "by_sha256": by_sha,
        "by_regime": by_regime,
        "by_tag": by_tag,
        "by_base": by_base,
        "by_metric": by_metric,
        "nogood_boundaries": nogood_bounds,
    }


def _save_index_snapshot(store, scope, doc, file_path=""):
    """Persist snapshot in SQLite `league_index_snapshots` + atomic JSON export when content_sha256 changes or disk missing."""
    sha = doc["content_sha256"]
    cur = store.one("SELECT content_sha256, revision, file_path FROM league_index_snapshots WHERE scope=?", (scope,))
    disk_missing = bool(file_path and not os.path.isfile(file_path))
    changed = (not cur) or (cur["content_sha256"] != sha) or disk_missing
    if not changed:
        return {
            "scope": scope, "changed": False, "content_sha256": sha,
            "revision": int(cur["revision"]), "file_path": cur.get("file_path") or file_path,
        }
    rev = (int(cur["revision"]) + 1) if (cur and cur["content_sha256"] != sha) else (int(cur["revision"]) if cur else 1)
    prev_sha = (cur["content_sha256"] if (cur and cur["content_sha256"] != sha) else (cur["content_sha256"] if cur else ""))
    doc_out = {**doc, "revision": rev, "prev_sha256": prev_sha, "index_path": file_path}
    payload = json.dumps(doc_out, indent=1, sort_keys=True, default=str) + "\n"
    ts = now()
    if file_path:
        _atomic_write_text(file_path, payload)
    store.x(
        "INSERT INTO league_index_snapshots(scope,content_sha256,payload_json,file_path,prev_sha256,revision,updated_at) "
        "VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(scope) DO UPDATE SET content_sha256=excluded.content_sha256, payload_json=excluded.payload_json, "
        "file_path=excluded.file_path, prev_sha256=excluded.prev_sha256, revision=excluded.revision, updated_at=excluded.updated_at",
        (scope, sha, payload, file_path, prev_sha, rev, ts),
    )
    return {"scope": scope, "changed": True, "content_sha256": sha, "revision": rev, "file_path": file_path}


def _write_index_sha256sums(idx_dir):
    if not idx_dir or not os.path.isdir(idx_dir):
        return ""
    lines = []
    idx_main = os.path.join(idx_dir, "INDEX.json")
    if os.path.isfile(idx_main):
        lines.append(f"{_sha256_file(idx_main)}  INDEX.json")
    pdir = os.path.join(idx_dir, "projects")
    if os.path.isdir(pdir):
        for fn in sorted(os.listdir(pdir)):
            if fn.endswith(".json"):
                fp = os.path.join(pdir, fn)
                if os.path.isfile(fp):
                    lines.append(f"{_sha256_file(fp)}  projects/{fn}")
    sums_path = os.path.join(idx_dir, "SHA256SUMS.txt")
    _atomic_write_text(sums_path, "\n".join(lines) + ("\n" if lines else ""))
    return sums_path


def sync_indexes(store, *, hub=None, project=None, force=False):
    """Synchronize per-project Map of Maps + fleet-wide Master Index of Indexes into SQLite and atomic JSON exports."""
    ensure_schema(store)
    idx_dir = _index_dir(store)
    all_projs = _league_projects(store)
    target_projs = [project] if (project and project in all_projs) else ([project] if (project and has_league(store, project)) else all_projs)
    if project and project not in all_projs and has_league(store, project):
        all_projs = sorted(set(all_projs) | {project})

    results = {}
    any_written = False
    with _LOCK:
        for pid in target_projs:
            doc = build_project_index(store, pid, hub=hub)
            fpath = os.path.join(idx_dir, "projects", f"{pid}.json") if idx_dir else ""
            if force and fpath and os.path.isfile(fpath):
                try:
                    os.unlink(fpath)
                except OSError:
                    pass
            res = _save_index_snapshot(store, pid, doc, file_path=fpath)
            results[pid] = res
            if res["changed"]:
                any_written = True

        # Build fleet-wide Master Index of Indexes across ALL league projects
        master_projects = {}
        tot_divs = tot_champs = tot_rcpts = tot_act_pk = tot_unp_pk = tot_runs = 0
        for pid in all_projs:
            snap = store.one("SELECT content_sha256, payload_json, file_path, revision, updated_at FROM league_index_snapshots WHERE scope=?", (pid,))
            if snap:
                pdoc = _json_loads(snap["payload_json"], {})
                psha = snap["content_sha256"]
                pfp = snap.get("file_path") or ""
                prev = int(snap["revision"])
            else:
                pdoc = build_project_index(store, pid, hub=hub)
                pfp = os.path.join(idx_dir, "projects", f"{pid}.json") if idx_dir else ""
                sres = _save_index_snapshot(store, pid, pdoc, file_path=pfp)
                psha, prev = sres["content_sha256"], sres["revision"]
                if sres["changed"]:
                    any_written = True
            divs = pdoc.get("divisions") or {}
            ch_n = sum(1 for d in divs.values() if d.get("trusted_champion"))
            rc_n = len(pdoc.get("receipts") or [])
            pks = pdoc.get("pockets") or {}
            act_p = int(pks.get("active_count") or 0)
            unp_p = int(pks.get("unported_count") or 0)
            runs_n = int((pdoc.get("checkin") or {}).get("active_runs") or 0)
            tot_divs += len(divs)
            tot_champs += ch_n
            tot_rcpts += rc_n
            tot_act_pk += act_p
            tot_unp_pk += unp_p
            tot_runs += runs_n
            master_projects[pid] = {
                "project": pid,
                "env_mode": pdoc.get("env_mode") or "open_fog",
                "revision": prev,
                "content_sha256": psha,
                "index_path": pfp,
                "divisions_count": len(divs),
                "champions_count": ch_n,
                "receipts_count": rc_n,
                "active_pockets": act_p,
                "unported_carryover": unp_p,
                "active_nogoods": len(pdoc.get("nogoods") or []),
                "corridor_band": (pdoc.get("corridor") or {}).get("band") or "UNCONFIGURED",
                "telescope_window_pct": (pdoc.get("telescope") or {}).get("window_pct", 1.5),
                "telescope_regime": (pdoc.get("telescope") or {}).get("regime", "nominal"),
                "telescope_scale": (pdoc.get("telescope") or {}).get("scale", 1.0),
                "noah_regime": (pdoc.get("noah_ark") or {}).get("regime") or "-",
                "active_runs": runs_n,
            }
        try:
            from . import colab as _colab
            colab_fleet_summary = _colab.summary_for_fleet(store)
        except Exception:
            colab_fleet_summary = {}
        master_doc = {
            "schema": "sb_league_master_index_v1",
            "generated_at": now(),
            "projects": master_projects,
            "cross_project_relations": _build_cross_project_relations(store, all_projs),
            "fleet_summary": {
                "projects_indexed": len(master_projects),
                "divisions_total": tot_divs,
                "champions_total": tot_champs,
                "receipts_total": tot_rcpts,
                "active_pockets_total": tot_act_pk,
                "unported_carryover_total": tot_unp_pk,
                "active_runs_total": tot_runs,
                "colab": colab_fleet_summary,
            },
        }
        master_doc["content_sha256"] = _canonical_sha256(master_doc)
        m_path = os.path.join(idx_dir, "INDEX.json") if idx_dir else ""
        if force and m_path and os.path.isfile(m_path):
            try:
                os.unlink(m_path)
            except OSError:
                pass
        m_res = _save_index_snapshot(store, "__master__", master_doc, file_path=m_path)
        sums_path = ""
        if idx_dir and (any_written or m_res["changed"] or force or not os.path.isfile(os.path.join(idx_dir, "SHA256SUMS.txt"))):
            sums_path = _write_index_sha256sums(idx_dir)
        elif idx_dir:
            sums_path = os.path.join(idx_dir, "SHA256SUMS.txt")
    return {
        "master": m_res,
        "projects": results,
        "sha256sums_path": sums_path,
        "index_dir": idx_dir or "",
    }


def get_project_index(store, project, *, hub=None, refresh=False, verify=False):
    """Return a project's deterministic Map of Maps (optionally refreshing atomic export and verifying integrity)."""
    ensure_schema(store)
    if refresh or not store.one("SELECT 1 n FROM league_index_snapshots WHERE scope=?", (project,)):
        sync_indexes(store, hub=hub, project=project, force=refresh)
    doc = build_project_index(store, project, hub=hub, verify_files=verify)
    snap = store.one("SELECT content_sha256, file_path, prev_sha256, revision, updated_at FROM league_index_snapshots WHERE scope=?", (project,))
    if snap:
        doc["revision"] = int(snap["revision"])
        doc["prev_sha256"] = snap.get("prev_sha256") or ""
        doc["index_path"] = snap.get("file_path") or ""
        doc["snapshot_sha256"] = snap["content_sha256"]
    if verify:
        doc["verification"] = verify_indexes(store, project=project)
    return doc


def get_master_index(store, *, hub=None, project_filter=None, refresh=False, verify=False):
    """Return fleet-wide Master Index of Indexes (scoped to `project_filter` for non-maintainer callers)."""
    ensure_schema(store)
    if refresh or not store.one("SELECT 1 n FROM league_index_snapshots WHERE scope='__master__'"):
        sync_indexes(store, hub=hub, project=project_filter, force=refresh)
    snap = store.one("SELECT payload_json, content_sha256, file_path, prev_sha256, revision, updated_at FROM league_index_snapshots WHERE scope='__master__'")
    doc = _json_loads((snap or {}).get("payload_json"), {
        "schema": "sb_league_master_index_v1", "projects": {}, "fleet_summary": {"projects_indexed": 0},
    })
    if project_filter:
        projs = doc.get("projects") or {}
        doc["projects"] = {k: v for k, v in projs.items() if k == project_filter}
        doc["scoped_to"] = project_filter
    if snap:
        doc["revision"] = int(snap["revision"])
        doc["content_sha256"] = snap["content_sha256"]
        doc["index_path"] = snap.get("file_path") or ""
        doc["prev_sha256"] = snap.get("prev_sha256") or ""
    if verify:
        doc["verification"] = verify_indexes(store, project=project_filter)
    return doc


def verify_indexes(store, *, project=None):
    """Verify cryptographic integrity of SQLite index snapshots, on-disk JSON exports, SHA256SUMS.txt, and receipt files."""
    ensure_schema(store)
    idx_dir = _index_dir(store)
    checks = []
    mismatches = []
    scopes = [project] if project else (["__master__"] + _league_projects(store))
    for sc in scopes:
        snap = store.one("SELECT * FROM league_index_snapshots WHERE scope=?", (sc,))
        if not snap:
            mismatches.append({"scope": sc, "error": "missing_sqlite_snapshot"})
            continue
        parsed = _json_loads(snap["payload_json"], {})
        if not parsed:
            mismatches.append({"scope": sc, "error": "corrupt_sqlite_json"})
            continue
        re_sha = _canonical_sha256(parsed)
        if re_sha != snap["content_sha256"]:
            mismatches.append({"scope": sc, "error": "sqlite_sha_mismatch", "expected": snap["content_sha256"], "actual": re_sha})
        fp = snap.get("file_path") or ""
        disk_ok = True
        if fp:
            if not os.path.isfile(fp):
                disk_ok = False
                mismatches.append({"scope": sc, "error": "missing_disk_export", "path": fp})
            else:
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        disk_doc = json.load(f)
                    d_sha = _canonical_sha256(disk_doc)
                    if d_sha != snap["content_sha256"]:
                        disk_ok = False
                        mismatches.append({"scope": sc, "error": "disk_sha_mismatch", "path": fp,
                                           "expected": snap["content_sha256"], "actual": d_sha})
                except Exception as e:
                    disk_ok = False
                    mismatches.append({"scope": sc, "error": f"disk_parse_error: {e}", "path": fp})
        checks.append({"scope": sc, "revision": int(snap["revision"]), "content_sha256": snap["content_sha256"],
                       "file_path": fp, "disk_ok": disk_ok})

    # Verify SHA256SUMS.txt if present
    sums_ok = True
    sums_path = os.path.join(idx_dir, "SHA256SUMS.txt") if idx_dir else ""
    if sums_path and os.path.isfile(sums_path):
        with open(sums_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                exp_h, rel = parts[0], parts[1].strip()
                fp = os.path.join(idx_dir, rel)
                if not os.path.isfile(fp):
                    sums_ok = False
                    mismatches.append({"scope": "SHA256SUMS.txt", "error": "missing_file", "path": rel})
                else:
                    act_h = _sha256_file(fp)
                    if act_h != exp_h:
                        sums_ok = False
                        mismatches.append({"scope": "SHA256SUMS.txt", "error": "file_sha_mismatch", "path": rel,
                                           "expected": exp_h, "actual": act_h})

    return {
        "ok": len(mismatches) == 0,
        "checked_scopes": len(checks),
        "checks": checks,
        "sha256sums_ok": sums_ok,
        "sha256sums_path": sums_path,
        "mismatches": mismatches,
    }


def _build_cross_project_relations(store, projects):
    """Cross-project inverted index highlighting exact tags, regimes, metrics, and SHA-256s shared across projects."""
    tags_map = {}
    reg_map = {}
    sha_map = {}
    metric_map = {}
    for pid in projects:
        snap = store.one("SELECT payload_json FROM league_index_snapshots WHERE scope=?", (pid,))
        pdoc = _json_loads((snap or {}).get("payload_json"), {})
        rel = pdoc.get("relations") or {}
        for k, refs in (rel.get("by_tag") or {}).items():
            tags_map.setdefault(k, {})[pid] = refs
        for k, info in (rel.get("by_regime") or {}).items():
            reg_map.setdefault(k, {})[pid] = info
        for k, refs in (rel.get("by_sha256") or {}).items():
            sha_map.setdefault(k, {})[pid] = refs
        for k, refs in (rel.get("by_metric") or {}).items():
            metric_map.setdefault(k, {})[pid] = refs
    return {
        "shared_tags": {k: v for k, v in sorted(tags_map.items()) if len(v) >= 2},
        "all_tags": {k: sorted(v.keys()) for k, v in sorted(tags_map.items())},
        "shared_regimes": {k: sorted(v.keys()) for k, v in sorted(reg_map.items()) if len(v) >= 2},
        "shared_sha256": {k: v for k, v in sorted(sha_map.items()) if len(v) >= 2},
        "shared_metrics": {k: sorted(v.keys()) for k, v in sorted(metric_map.items()) if len(v) >= 2},
    }


def query_relations(store, query, *, project=None):
    """Deterministically partition divisions, entries, pockets, and nogoods into what IS and IS NOT related to `query`.

    Matches via exact cryptographic hash/prefix, explicit structural tags, exact regime/base/division/id, and
    normalized structural tokens — never probabilistic guesswork. Explicitly returns:
    - `related`: positive verified/in-flight matches with exact `match_reasons`
    - `excluded_or_unrelated`: matching `nogood_boundaries`, `falsified_pockets`, `rejected_F_entries`, and
      `orthogonal_divisions` (`zero_key_overlap`) confirmed NOT mathematically linked.
    """
    ensure_schema(store)
    q_raw = (query or "").strip()
    if not q_raw:
        raise ValueError("query is required")
    q_low = q_raw.lower()
    q_toks = _struct_tokens(q_raw)
    q_is_hex = bool(re.fullmatch(r"[0-9a-f]{8,64}", q_low))

    projs = [project] if project else _league_projects(store)
    rel_divs = []
    rel_champs = []
    rel_pockets = []
    rel_entries = []
    nogood_bounds = []
    falsified_pockets = []
    rejected_f = []
    orthogonal_divs = []

    for pid in projs:
        v = view(store, pid, include_retired_nogoods=False)
        pkts = list_pockets(store, pid, include_closed=True)["pockets"]
        matched_divs_in_proj = set()

        for d in v["divisions"]:
            slug = d["slug"]
            d_tags = _norm_tags((d.get("metadata") or {}).get("tags"))
            d_reg = (d.get("current_regime") or "").lower()
            d_met = (d.get("primary_metric") or "").lower()
            reasons = []
            if q_low == slug.lower() or q_low in slug.lower():
                reasons.append("exact_division")
            if q_low in d_tags:
                reasons.append(f"exact_tag:{q_low}")
            elif q_toks & set(d_tags):
                reasons.append("tag_overlap:" + ",".join(sorted(q_toks & set(d_tags))))
            if d_reg and (q_low == d_reg or q_low in d_reg):
                reasons.append(f"exact_regime:{d['current_regime']}")
            if d_met and q_low == d_met:
                reasons.append(f"exact_metric:{d['primary_metric']}")
            d_toks = _struct_tokens(slug, d.get("title"), d.get("gate_spec"), d_reg, d_tags)
            if not reasons and (q_toks & d_toks):
                reasons.append("structural_key:" + ",".join(sorted(q_toks & d_toks)[:4]))

            entry_hit_in_div = False
            for e in d["entries"]:
                e_tags = _norm_tags((e.get("secondary") or {}).get("tags"))
                e_sha = (e.get("receipt_sha256") or "").lower()
                e_reg = (e.get("regime") or d.get("current_regime") or "").lower()
                e_reasons = []
                if q_low == e["id"].lower() or q_low in e["name"].lower():
                    e_reasons.append("exact_entry")
                if q_is_hex and e_sha and e_sha.startswith(q_low):
                    e_reasons.append(f"exact_sha256:{e_sha[:12]}")
                if q_low in e_tags:
                    e_reasons.append(f"exact_tag:{q_low}")
                elif q_toks & set(e_tags):
                    e_reasons.append("tag_overlap:" + ",".join(sorted(q_toks & set(e_tags))))
                if e_reg and (q_low == e_reg or q_low in e_reg):
                    e_reasons.append(f"exact_regime:{e.get('regime') or d.get('current_regime')}")
                if not e_reasons:
                    e_toks = _struct_tokens(e["name"], e.get("note"), e_reg, e_tags)
                    if q_toks & e_toks:
                        e_reasons.append("structural_key:" + ",".join(sorted(q_toks & e_toks)[:4]))
                if e_reasons:
                    entry_hit_in_div = True
                    rec = {
                        "project": pid, "division": slug, "id": e["id"], "name": e["name"],
                        "state": e["display_state"], "belnap": e["belnap"], "value": e["primary_value"],
                        "regime": e["regime"], "receipt_sha256": e["receipt_sha256"],
                        "tags": e_tags, "match_reasons": e_reasons,
                    }
                    if e["belnap"] == "F":
                        rec["scout_eligible"] = (e.get("scout_status") == "SCOUT_ELIGIBLE")
                        rejected_f.append(rec)
                    elif e["belnap"] == "T":
                        rel_champs.append(rec)
                    else:
                        rel_entries.append(rec)

            if reasons or entry_hit_in_div:
                matched_divs_in_proj.add(slug)
                if reasons:
                    rel_divs.append({
                        "project": pid, "division": slug, "kind": d["kind"],
                        "regime": d["current_regime"], "tags": d_tags,
                        "empty": d["empty"], "match_reasons": reasons,
                    })
            else:
                orthogonal_divs.append({
                    "project": pid, "division": slug, "kind": d["kind"],
                    "regime": d["current_regime"], "reason": "zero_key_overlap",
                })

        for p in pkts:
            p_tags = _norm_tags(p.get("tags"))
            p_sha = (p.get("receipt_sha256") or "").lower()
            p_base = (p.get("base_ref") or "").lower()
            p_reasons = []
            if q_low == p["id"].lower() or q_low in p["name"].lower():
                p_reasons.append("exact_pocket")
            if q_is_hex and p_sha and p_sha.startswith(q_low):
                p_reasons.append(f"exact_sha256:{p_sha[:12]}")
            if q_low in p_tags:
                p_reasons.append(f"exact_tag:{q_low}")
            elif q_toks & set(p_tags):
                p_reasons.append("tag_overlap:" + ",".join(sorted(q_toks & set(p_tags))))
            if p_base and (q_low == p_base or q_low in p_base):
                p_reasons.append(f"exact_base:{p['base_ref']}")
            if not p_reasons:
                p_toks = _struct_tokens(p["name"], p["division"], p.get("base_ref"), p.get("note"), p_tags)
                if q_toks & p_toks:
                    p_reasons.append("structural_key:" + ",".join(sorted(q_toks & p_toks)[:4]))
            if p_reasons:
                prec = {
                    "project": pid, "division": p["division"], "id": p["id"], "name": p["name"],
                    "status": p["status"], "expected_gain": p["expected_gain"], "base_ref": p["base_ref"],
                    "receipt_sha256": p["receipt_sha256"], "tags": p_tags, "match_reasons": p_reasons,
                }
                if p["status"] == "FALSIFIED":
                    prec["falsified_reason"] = p["falsified_reason"]
                    falsified_pockets.append(prec)
                else:
                    rel_pockets.append(prec)

        for n in v["nogoods"]:
            n_reg = (n.get("regime_scope") or "").lower()
            n_pat = n.get("match_pattern") or ""
            n_reasons = []
            if q_low == n["id"].lower():
                n_reasons.append("exact_nogood")
            if n_reg and (q_low == n_reg or q_low in n_reg):
                n_reasons.append(f"exact_regime:{n['regime_scope']}")
            if n_pat:
                try:
                    if re.search(n_pat, q_raw, re.I):
                        n_reasons.append(f"pattern_match:/{n_pat}/")
                except re.error:
                    if n_pat.lower() in q_low:
                        n_reasons.append(f"pattern_match:{n_pat}")
            if n["division"] in matched_divs_in_proj and n["brine_hard"]:
                n_reasons.append(f"division_brine_hard:{n['division']}")
            if not n_reasons:
                n_toks = _struct_tokens(n["rule"], n["division"], n_reg, n_pat)
                if q_toks & n_toks:
                    n_reasons.append("structural_key:" + ",".join(sorted(q_toks & n_toks)[:4]))
            if n_reasons:
                nogood_bounds.append({
                    "project": pid, "division": n["division"], "id": n["id"],
                    "brine_hard": n["brine_hard"], "regime_scope": n["regime_scope"],
                    "match_pattern": n_pat, "rule": n["rule"], "match_reasons": n_reasons,
                })

    return {
        "query": q_raw,
        "projects_searched": projs,
        "related": {
            "divisions": rel_divs,
            "verified_T": rel_champs,
            "pockets": rel_pockets,
            "in_flight_or_contested": rel_entries,
        },
        "excluded_or_unrelated": {
            "nogood_boundaries": nogood_bounds,
            "falsified_pockets": falsified_pockets,
            "rejected_F_entries": rejected_f,
            "orthogonal_divisions": orthogonal_divs,
        },
        "counts": {
            "related_total": len(rel_divs) + len(rel_champs) + len(rel_pockets) + len(rel_entries),
            "nogood_boundaries": len(nogood_bounds),
            "falsified_pockets": len(falsified_pockets),
            "rejected_F": len(rejected_f),
            "orthogonal_divisions": len(orthogonal_divs),
        },
    }


def render_compact_brief(store, project, *, max_chars=1150):
    """Compaction-proof 4-bit closed-game league brief for rehydrate_block, handoff, and `sb chain`, or ''."""
    if not project or not has_league(store, project):
        return ""
    v = view(store, project)
    cfg = get_loop_config(store, project)
    pend = pending_closeouts(store, project, hours=48, limit=5)
    hl = _active_high_leverage_divisions(store, project, cfg)
    env_tag = f" env={cfg['env_mode']}" if cfg["configured"] else ""
    lines = [f"CLOSED-GAME LEAGUE [{project}]{env_tag} (compaction-proof; `sb league` / `sb league poker`):"]
    if cfg.get("fast_lane_rule"):
        lines.append(f"- FAST-LANE: {cfg['fast_lane_rule'][:180]}")
    cev = _corridor_eval(store, project, cfg)
    tv = _telescope_view(cfg)
    if cev.get("configured"):
        now_s = f"{cev['current_value']:g}" if cev.get("current_value") is not None else "none"
        tel_s = f" tel={tv['window_pct']:.2f}%({tv['regime']},{tv['scale']:.2f}x)" if tv["enabled"] else ""
        lines.append(
            f"- CORRIDOR[{cev.get('division') or '*'}]: L={cev.get('L')} M={cev.get('M')} H={cev.get('H')} "
            f"| now={now_s} [{cev['band']}]{tel_s} ({cev['steering'][:80]})"
        )
    elif tv["enabled"]:
        lines.append(f"- TELESCOPE: window={tv['window_pct']:.2f}% ({tv['regime']}, scale={tv['scale']:.2f}x, [{tv['min_pct']:g}..{tv['max_pct']:g}]%)")
    pkts = list_pockets(store, project)
    if pkts["unported_count"]:
        unp_s = ", ".join(
            f"{p['name']}" + (f"({p['expected_gain']})" if p["expected_gain"] else "")
            for p in pkts["pockets"] if p["status"] == "UNPORTED_CARRYOVER"
        )[:220]
        lines.append(f"- UNPORTED CARRYOVER ({pkts['unported_count']}): {unp_s}")
    elif pkts["active_count"]:
        act_s = ", ".join(
            f"{p['name']}" + (f"({p['expected_gain']})" if p["expected_gain"] else "")
            for p in pkts["pockets"][:5]
        )[:220]
        lines.append(f"- ACTIVE POCKETS ({pkts['active_count']}): {act_s}")
    if hl:
        hl_s = ", ".join(f"{d['slug']}{'[EMPTY]' if d['empty'] else '[T]'}" for d in hl[:6])
        lines.append(f"- HIGH-LEV/POCKETS: {hl_s}")
    elif v["empty_slots"]:
        lines.append("- EMPTY SLOTS: " + ", ".join(v["empty_slots"][:6]))
    sutton = store.q(
        "SELECT id, division FROM league_pokes WHERE project=? AND kind='SUTTON_BOUND_ESCALATE' AND acked_at='' "
        "ORDER BY created_at DESC LIMIT 3",
        (project,),
    )
    if sutton:
        lines.append("- SUTTON ESCALATE: " + ", ".join(f"{r['division']}({r['id']})" for r in sutton)
                     + " (`sb league poker`)")
    champs = [
        f"{d['slug']}={d['trusted_champion']['name']}({d['trusted_champion']['primary_value']})"
        for d in v["divisions"] if d.get("trusted_champion")
    ]
    if champs:
        lines.append("- CHAMPS[T]: " + "; ".join(champs[:5]))
    active_birds = [b for b in (v.get("birds") or []) if b.get("status") in ("dispatched", "flying")]
    if active_birds:
        lines.append("- BIRDS: " + "; ".join(f"{b['id']}({b['division']}->{b['target_milestone']})" for b in active_birds[:3]))
    open_adv = v.get("advisories") or []
    if open_adv:
        adv_s = "; ".join(f"{a['id']}[{a['category']}]({a['tuple_arity']}-tuple): {a['title'][:60]}" for a in open_adv[:2])
        lines.append(f"- ADVISORY (opt-in, no launch/veto): {adv_s} (`sb league advisory`)")
    if pend["count"]:
        ids = ", ".join(x["job_id"] for x in pend["pending"][:3])
        lines.append(f"- PENDING CLOSEOUTS ({pend['count']}): {ids} (`sb league pending`)")
    for inv in (cfg.get("invariants") or [])[:3]:
        lines.append(f"- INVARIANT: {inv[:150]}")
    hard_ng = [n for n in v["nogoods"] if n.get("brine_hard")]
    if hard_ng:
        lines.append("- BRINE_HARD: " + "; ".join(n["rule"][:90] for n in hard_ng[:3]))
    g_tags = []
    if cfg.get("strict_monotonic_promote"):
        g_tags.append("strict_monotonic")
    if cfg.get("require_attest_promote"):
        g_tags.append("require_attest")
    if cfg.get("max_err_ceiling") is not None:
        g_tags.append(f"err<={cfg['max_err_ceiling']:g}")
    if cfg.get("sutton_regime_gate"):
        g_tags.append("sutton_regime_gate")
    if cfg.get("private_hold_until"):
        g_tags.append(f"private_hold<={cfg['private_hold_until']}")
    if cfg.get("zero_hutter_guard"):
        g_tags.append("zero_hutter")
    if cfg.get("host_auto_ingest"):
        g_tags.append("host_auto_ingest")
    if cfg.get("publish_allow_public"):
        g_tags.append("public_publish=attested_clean_only")
    g_tags.append("coprocessor_axiom0=MANDATORY(no_exceptions)")
    if g_tags:
        lines.append("- HOST_GUARDS: " + ", ".join(g_tags))
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars - 3].rstrip() + "..."
    return out


def context_summary(store, project):
    """Compact league snapshot for `hub.project_context()` / `sb context`, or None when project has no league."""
    if not has_league(store, project):
        return None
    v = view(store, project)
    cfg = get_loop_config(store, project)
    pend = pending_closeouts(store, project, hours=48, limit=5)
    cev = _corridor_eval(store, project, cfg)
    pkts = list_pockets(store, project)
    unacked_sutton = [
        {"id": r["id"], "division": r["division"], "created_at": r["created_at"]}
        for r in store.q(
            "SELECT id, division, created_at FROM league_pokes WHERE project=? AND kind='SUTTON_BOUND_ESCALATE' "
            "AND acked_at='' ORDER BY created_at DESC LIMIT 5",
            (project,),
        )
    ]
    champions = []
    contested = []
    scout_eligible = []
    for d in v["divisions"]:
        ch = d.get("trusted_champion")
        if ch:
            champions.append({
                "division": d["slug"], "entry_id": ch["id"], "name": ch["name"],
                "metric": d["primary_metric"], "value": ch["primary_value"],
                "regime": d["current_regime"] or ch["regime"],
            })
        for e in d["entries"]:
            if e["belnap"] == "B":
                contested.append({
                    "division": d["slug"], "entry_id": e["id"], "name": e["name"],
                    "pending_action": e["pending_action"],
                    "obs": f"{e['obs_count']}/{e['delay_until_obs']}",
                })
            elif e["belnap"] == "F" and e["scout_status"] == "SCOUT_ELIGIBLE":
                scout_eligible.append({
                    "division": d["slug"], "entry_id": e["id"], "name": e["name"],
                    "from_regime": e["regime"], "to_regime": e["scout_regime"],
                })
    return {
        "divisions": len(v["divisions"]),
        "empty_slots": v["empty_slots"],
        "env_mode": cfg["env_mode"],
        "loop_config": cfg if cfg["configured"] else None,
        "corridor": cev if cev.get("configured") else None,
        "telescope": _telescope_view(cfg) if cfg["configured"] else None,
        "pockets": {
            "active_count": pkts["active_count"],
            "unported_count": pkts["unported_count"],
            "unported": [{"id": p["id"], "name": p["name"], "division": p["division"], "expected_gain": p["expected_gain"]}
                         for p in pkts["pockets"] if p["status"] == "UNPORTED_CARRYOVER"][:8],
            "active": [{"id": p["id"], "name": p["name"], "division": p["division"], "expected_gain": p["expected_gain"]}
                       for p in pkts["pockets"] if p["status"] == "ACTIVE"][:8],
        },
        "high_leverage_open": [d["slug"] for d in _active_high_leverage_divisions(store, project, cfg) if d["empty"]],
        "pending_closeouts": {"count": pend["count"], "jobs": [x["job_id"] for x in pend["pending"][:5]]},
        "unacked_sutton": unacked_sutton,
        "champions": champions,
        "contested": contested[:8],
        "scout_eligible": scout_eligible[:8],
        "birds": [
            {"id": b["id"], "division": b["division"], "entry_id": b["entry_id"],
             "target_milestone": b["target_milestone"], "status": b["status"],
             "plank_scale": b["plank_scale"], "offsets": b["telescope_offsets"],
             "ants": len(b["ants"]), "planks": len(b["seam_planks"]),
             "brine": len(b["brine_nogoods"])}
            for b in (v.get("birds") or []) if b.get("status") in ("dispatched", "flying")
        ][:6],
        "nogoods": [
            {"id": n["id"], "division": n["division"], "rule": n["rule"],
             "regime_scope": n["regime_scope"], "brine_hard": n["brine_hard"]}
            for n in v["nogoods"][:12]
        ],
        "advisories": [
            {"id": a["id"], "division": a["division"], "category": a["category"],
             "title": a["title"], "tuple_arity": a["tuple_arity"],
             "tuple_preview": a["tuple_preview"], "confidence": a["confidence"],
             "rule_id": a["rule_id"], "status": a["status"]}
            for a in (v.get("advisories") or [])[:ADVISORY_MAX_SURFACED]
        ],
    }


def import_chart(store, project, data, *, actor="owner"):
    """Idempotently import `sb_league_v1` JSON into `project`'s league."""
    ensure_schema(store)
    if not isinstance(data, dict):
        raise ValueError("import payload must be a JSON object")
    schema = data.get("schema") or ""
    imported_divs = 0
    imported_entries = 0
    imported_nogoods = 0

    if schema == "atlas.hutter_league_chart.v1" or ("milestones" in data and isinstance(data.get("divisions"), dict)):
        targets = data.get("targets") or {}
        for m in data.get("milestones") or []:
            slug = _norm_slug(m.get("slot") or "milestone", "milestone")
            upsert_division(store, project, {
                "slug": slug, "title": slug, "kind": "milestone",
                "gate_spec": m.get("gate") or "", "metadata": {"targets": targets},
            }, actor=actor)
            imported_divs += 1
            if (m.get("state") or "EMPTY").upper() != "EMPTY" and m.get("receipt"):
                upsert_entry(store, project, {
                    "division": slug, "name": m.get("arm") or slug,
                    "state": m.get("state") or "T", "champion": (m.get("state") or "").upper() == "T",
                    "receipt_path": str(m.get("receipt") or ""),
                }, actor=actor)
                imported_entries += 1

        for div_slug, rows in (data.get("divisions") or {}).items():
            if not isinstance(rows, list):
                continue
            metric = "all_bpt" if any("all_bpt" in r for r in rows if isinstance(r, dict)) else (
                "out" if any("out" in r for r in rows if isinstance(r, dict)) else (
                    "bytes" if any("bytes" in r for r in rows if isinstance(r, dict)) else ""
                )
            )
            upsert_division(store, project, {
                "slug": div_slug, "title": div_slug, "kind": "bracket",
                "primary_metric": metric, "direction": "min",
            }, actor=actor)
            imported_divs += 1
            best_t = None
            for r in rows:
                if not isinstance(r, dict):
                    continue
                name = r.get("name") or r.get("arm")
                if not name:
                    continue
                st = (r.get("state") or "U").strip().upper()
                if st not in BELNAP_STATES:
                    st = "U"
                val = r.get(metric) if metric else None
                rp = r.get("receipt") or r.get("path") or ""
                sec = {k: v for k, v in r.items() if k not in ("name", "arm", "state", "receipt", "path", "note", metric) and v is not None}
                want_champ = False
                if st == "T" and rp and best_t is None:
                    want_champ = True
                    best_t = name
                upsert_entry(store, project, {
                    "division": div_slug, "name": name, "state": st,
                    "value": val, "secondary": sec, "receipt_path": str(rp),
                    "note": str(r.get("note") or ""), "champion": want_champ,
                }, actor=actor)
                imported_entries += 1

        for div_slug, rules in (data.get("nogood_rules") or {}).items():
            if not isinstance(rules, list):
                continue
            for item in rules:
                if isinstance(item, str) and item.strip():
                    add_nogood(store, project, {"division": div_slug, "rule": item.strip()}, actor=actor)
                    imported_nogoods += 1
                elif isinstance(item, dict):
                    rule_txt = (item.get("void") or item.get("rule") or item.get("text") or "").strip()
                    if not rule_txt:
                        continue
                    reprobe = (item.get("reprobe_when") or "").strip()
                    is_hard = bool(item.get("brine_hard")) or ("hard brine" in reprobe.lower()) or reprobe.lower().startswith("never")
                    ev = f"reprobe_when: {reprobe}" if reprobe else (item.get("evidence") or "")
                    add_nogood(store, project, {
                        "division": div_slug,
                        "rule": rule_txt,
                        "regime_scope": (item.get("regime") or item.get("regime_scope") or "").strip(),
                        "match_pattern": (item.get("match_pattern") or item.get("pattern") or "").strip(),
                        "brine_hard": is_hard,
                        "evidence": ev,
                    }, actor=actor)
                    imported_nogoods += 1
        return {
            "project": project,
            "source_schema": schema or "atlas.hutter_league_chart.v1",
            "divisions_imported": imported_divs,
            "entries_imported": imported_entries,
            "nogoods_imported": imported_nogoods,
        }

    # Generic sb_league_v1 import
    for d in data.get("divisions") or []:
        if not isinstance(d, dict):
            continue
        upsert_division(store, project, d, actor=actor)
        imported_divs += 1
        for e in d.get("entries") or []:
            if isinstance(e, dict):
                upsert_entry(store, project, {**e, "division": d.get("slug") or d.get("division")}, actor=actor)
                imported_entries += 1
    for ng in data.get("nogoods") or []:
        if isinstance(ng, dict):
            add_nogood(store, project, ng, actor=actor)
            imported_nogoods += 1
    return {
        "project": project,
        "source_schema": schema or SCHEMA_VERSION,
        "divisions_imported": imported_divs,
        "entries_imported": imported_entries,
        "nogoods_imported": imported_nogoods,
    }
