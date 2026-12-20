"""Deterministic OOFDA (Observe -> Orient -> Falsify -> Decide -> Act) trigger, fail-closed phase gate, and receipt ledger.

Extends Boyd's OODA loop with a mandatory Popperian S=0 falsification precondition strictly BEFORE Decide and Act:
  TRIGGERED -> OBSERVE -> ORIENT -> FALSIFY -> DECIDE -> ACT -> DONE

Hard invariants (fail-closed, zero prose trust):
- Deterministic trigger: matches owner `OOFDA` prompt trigger (mirroring `ethnographic note` detection across
  PreInvocation/UserPromptSubmit hook, hub `send`, and transcript capture) with zero probabilistic guessing.
- Launch gate: while a project has an ACTIVE OOFDA cycle in any phase before `ACT` (or if `falsify_ok != 1`),
  Switchboard refuses new impulsive launches (`sb run` / `POST /api/jobs`, `sb queue add`, `sb queue start`,
  `sb queue resume`) without killing or interrupting already-running jobs.
- Strict ordering & monotonicity: cannot skip phases, cannot step backward, cannot enter `DECIDE` or `ACT`
  without a host-verified `FALSIFY` receipt (`verdict == "SURVIVED"` backed by at least one verified mechanical
  artifact: live `sb attest` receipt `att-...`, real nogood-bank file check, real pinned evidence file, or
  verified `monkey_bound_audit_stopcap_receipt_v1` JSON). Prose-only falsification fails closed.
- Immutable terminal states: `FALSIFIED` -> `ABORTED` (permanently blocks `DECIDE`/`ACT` on that cycle),
  `MONKEY_BOUND_CAP` -> `CAPPED` (records structured `residual_check_surface` for Airlock inspection),
  `DONE`, and `OVERRIDDEN` (owner-only break-glass, never callable by any agent).
- Cryptographic hash chain: every transition issues a receipt `oof-<8hex>` chained via `prev_hash` -> `receipt_hash`
  (canonical SHA-256) and mirrors committed receipts into Switchboard's Verified Ledger (`switchboard/ledger.py`).
"""
import hashlib
import json
import os
import re
import secrets
import threading

from . import claims, ledger as vledger, transcript
from .store import epoch, new_id, now

SCHEMA_CYCLE = "oofda_cycle_v1"
SCHEMA_RECEIPT = "oofda_phase_receipt_v1"
STOPCAP_SCHEMA = "monkey_bound_audit_stopcap_receipt_v1"
STOPCAP_VALID_DECISIONS = frozenset({
    "CONTINUE",
    "SEAL_WITH_AIRLOCK_RESIDUAL_FLAG",
    "ESCALATE_TO_LEAD_OR_OWNER",
})

MARKER = "[SB-OOFDA-TRIGGERED]"
GENESIS_HASH = "0" * 64

PHASES = ("OBSERVE", "ORIENT", "FALSIFY", "DECIDE", "ACT")
NEXT_PHASE = {
    "TRIGGERED": "OBSERVE",
    "OBSERVE": "ORIENT",
    "ORIENT": "FALSIFY",
    "FALSIFY": "DECIDE",
    "DECIDE": "ACT",
    "ACT": "DONE",
}
ACTIVE_STATE = "ACTIVE"
TERMINAL_STATES = frozenset({"DONE", "ABORTED", "CAPPED", "OVERRIDDEN"})
FALSIFY_VERDICTS = frozenset({"SURVIVED", "FALSIFIED", "MONKEY_BOUND_CAP"})

CYCLE_ID_RX = re.compile(r"\boofda-\d{10}-[0-9a-f]{6}\b")
RECEIPT_ID_RX = re.compile(r"\boof-[0-9a-f]{8}\b")
ATTEST_ID_RX = re.compile(r"\Aatt-[0-9a-f]{8}\Z")
HEX_SHA_RX = re.compile(r"\A[0-9a-fA-F]{12,64}\Z")

SETTING_POLICY = "oofda_policy"
SETTING_SEEN = "oofda_seen"
SETTING_LAST = "oofda_last_trigger"

_NON_OWNER_PREFIXES = (
    "[from ",
    "[sb batch ",
    "[Switchboard",
    "[switchboard message ",
    "[CROSS-PROJECT AIRLOCK",
    "[AIRLOCK:",
    "[sb:",
    "[SB-OOFDA",
    "You are agent '",
    "OWNER PAUSE NOTICE",
    "OWNER RESUME NOTICE",
    "/",
)

# Prefix trigger (case-insensitive, exact mirror of `ethnographic note` prefix trigger).
_PREFIX_TRIGGER_RX = re.compile(
    r"^\s*(?:[\[\(\"'*`]+\s*)?oofda(?=$|[\s:,\-\u2014.!\]\)\"'`])",
    re.I,
)
# Standalone all-caps `OOFDA` token anywhere in an owner prompt (excluding meta-questions/negations).
_CAPS_TOKEN_RX = re.compile(r"(?<![A-Za-z0-9_])OOFDA(?![A-Za-z0-9_])")
_META_QUESTION_RX = re.compile(
    r"\b(?:what|how|why|where|when|explain|describe|define|show|list|check\s+if|does|is|did)\b",
    re.I,
)
_NEGATION_CTRL_RX = re.compile(
    r"\b(?:cancel|clear|override|disable|disarm|release|drop|turn\s+off|stop|exit|don't|dont|do\s+not|not|without|never)\b"
    r"(?:\s+\w+){0,3}\s+oofda\b",
    re.I,
)

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS oofda_cycles (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  agent TEXT NOT NULL DEFAULT '',
  triggered_by TEXT NOT NULL,
  trigger_source TEXT NOT NULL DEFAULT 'api',
  trigger_text TEXT NOT NULL DEFAULT '',
  prompt_hash TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'ACTIVE',
  phase TEXT NOT NULL DEFAULT 'TRIGGERED',
  seq INTEGER NOT NULL DEFAULT 0,
  last_receipt_id TEXT NOT NULL DEFAULT '',
  last_hash TEXT NOT NULL,
  falsify_ok INTEGER NOT NULL DEFAULT 0,
  falsify_verdict TEXT NOT NULL DEFAULT '',
  falsify_receipt_id TEXT NOT NULL DEFAULT '',
  monkey_bound_capped INTEGER NOT NULL DEFAULT 0,
  residual_surface_json TEXT NOT NULL DEFAULT '[]',
  snapshot_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  closed_at TEXT
);
CREATE INDEX IF NOT EXISTS oofda_cycles_proj_state ON oofda_cycles(project, state, updated_at);
CREATE INDEX IF NOT EXISTS oofda_cycles_proj_hash ON oofda_cycles(project, prompt_hash);

CREATE TABLE IF NOT EXISTS oofda_receipts (
  id TEXT PRIMARY KEY,
  cycle_id TEXT NOT NULL,
  project TEXT NOT NULL,
  seq INTEGER NOT NULL,
  phase TEXT NOT NULL,
  actor TEXT NOT NULL,
  verdict TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL,
  evidence_json TEXT NOT NULL DEFAULT '{}',
  prev_hash TEXT NOT NULL,
  receipt_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS oofda_receipts_cycle_seq ON oofda_receipts(cycle_id, seq);
CREATE INDEX IF NOT EXISTS oofda_receipts_proj ON oofda_receipts(project, created_at);
"""


def _store(hub_or_store):
    return hub_or_store.s if hasattr(hub_or_store, "s") else hub_or_store


def init(store):
    """Create canonical OOFDA cycle and hash-chained receipt tables idempotently."""
    s = _store(store)
    with s.lock:
        s.db.executescript(SCHEMA)


def _ensure_tables(s):
    try:
        s.one("SELECT 1 FROM oofda_cycles LIMIT 1")
    except Exception:
        init(s)


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _new_receipt_id():
    return "oof-" + secrets.token_hex(4)


def _compute_receipt_hash(rec):
    body = {
        "id": rec["id"],
        "cycle_id": rec["cycle_id"],
        "project": rec["project"],
        "seq": int(rec["seq"]),
        "phase": rec["phase"],
        "actor": rec["actor"],
        "verdict": rec["verdict"],
        "summary": rec["summary"],
        "evidence": rec["evidence"],
        "prev_hash": rec["prev_hash"],
        "created_at": rec["created_at"],
    }
    return _sha256_bytes(_canonical(body).encode("utf-8"))


def prompt_digest(text):
    """Stable short digest over normalized owner prompt text for idempotent OOFDA trigger dedup."""
    norm = " ".join((text or "").strip().split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def matches_oofda_trigger(text):
    """True iff owner input deterministically invokes OOFDA mode (zero probabilistic guessing).

    Triggers on:
    1) Prefix `OOFDA` (case-insensitive, mirroring `ethnographic note`): e.g. `OOFDA`, `oofda -- check queue`, `[OOFDA] ...`.
    2) Standalone all-caps `OOFDA` command token in an owner prompt (excluding meta-questions ending in `?`
       or explicit negation/cancellation phrases such as `cancel OOFDA`).
    Never triggers on agent/system envelopes, slash commands, already-tagged prompts, or Boyd's `OODA` without `F`.
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if MARKER in stripped or "[SB-OOFDA" in stripped:
        return False
    if stripped.startswith(_NON_OWNER_PREFIXES):
        return False
    if _PREFIX_TRIGGER_RX.match(stripped):
        return True
    if _CAPS_TOKEN_RX.search(stripped):
        if _NEGATION_CTRL_RX.search(stripped):
            return False
        if stripped.endswith("?") and _META_QUESTION_RX.search(stripped):
            return False
        return True
    return False


def _policy_map(s):
    raw = s.setting(SETTING_POLICY, {})
    return dict(raw) if isinstance(raw, dict) else {}


def project_policy(hub_or_store, project):
    """Return OOFDA policy dict for `project` (`require_oofda` defaults to False until armed or enabled by owner)."""
    s = _store(hub_or_store)
    pol = _policy_map(s).get(project) or {}
    return {
        "project": project,
        "require_oofda": bool(pol.get("require_oofda", False)),
    }


def set_project_policy(hub_or_store, project, *, require_oofda, actor="owner"):
    """Owner-only: enable or disable persistent strict OOFDA launch gating on a project."""
    if actor != "owner":
        raise PermissionError("only the owner may change project OOFDA policy")
    if not project:
        raise ValueError("project is required")
    s = _store(hub_or_store)
    with _LOCK:
        cur = _policy_map(s)
        cur[project] = {"require_oofda": bool(require_oofda), "updated_at": now()}
        s.set_setting(SETTING_POLICY, cur)
    s.event("owner", "system", f"oofda policy for {project}: require_oofda={bool(require_oofda)}")
    return project_policy(s, project)


def _project_snapshot(s, project):
    """Capture live host-verified snapshot (running jobs preserved + canonical queue counts) at trigger/observe time."""
    live_jobs = []
    try:
        rows = s.q(
            "SELECT id, name, host, agent, state, started_at FROM jobs "
            "WHERE project=? AND state IN ('running','queued') ORDER BY id DESC LIMIT 20",
            (project,),
        )
        live_jobs = [
            {
                "id": r["id"],
                "name": r.get("name") or "",
                "host": r.get("host") or "",
                "agent": r.get("agent") or "",
                "state": r.get("state") or "",
            }
            for r in rows
        ]
    except Exception:
        live_jobs = []
    queue_counts = {}
    try:
        qrows = s.q(
            "SELECT state, COUNT(*) AS n FROM project_queue WHERE project=? GROUP BY state",
            (project,),
        )
        queue_counts = {str(r["state"]): int(r["n"]) for r in qrows}
    except Exception:
        queue_counts = {}
    return {
        "captured_at": now(),
        "live_jobs_count": len(live_jobs),
        "live_jobs": live_jobs[:10],
        "queue_counts": queue_counts,
    }


def _jload(raw, default):
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        v = json.loads(raw)
        return v if isinstance(v, type(default)) else default
    except Exception:
        return default


def _receipt_view(row):
    return {
        "schema": SCHEMA_RECEIPT,
        "id": row["id"],
        "cycle_id": row["cycle_id"],
        "project": row["project"],
        "seq": int(row["seq"]),
        "phase": row["phase"],
        "actor": row["actor"],
        "verdict": row["verdict"] or None,
        "summary": row["summary"],
        "evidence": _jload(row["evidence_json"], {}),
        "prev_hash": row["prev_hash"],
        "receipt_hash": row["receipt_hash"],
        "created_at": row["created_at"],
    }


def _cycle_view(s, row, *, include_receipts=False):
    if not row:
        return None
    state = row["state"]
    phase = row["phase"]
    falsify_ok = bool(row["falsify_ok"])
    next_req = NEXT_PHASE.get(phase) if state == ACTIVE_STATE else None
    launch_blocked = bool(state == ACTIVE_STATE and (phase != "ACT" or not falsify_ok))
    out = {
        "schema": SCHEMA_CYCLE,
        "id": row["id"],
        "project": row["project"],
        "agent": row["agent"] or None,
        "triggered_by": row["triggered_by"],
        "trigger_source": row["trigger_source"],
        "trigger_text": row["trigger_text"],
        "prompt_hash": row["prompt_hash"],
        "state": state,
        "phase": phase,
        "next_phase": next_req,
        "seq": int(row["seq"]),
        "last_receipt_id": row["last_receipt_id"],
        "last_hash": row["last_hash"],
        "falsify_ok": falsify_ok,
        "falsify_verdict": row["falsify_verdict"] or None,
        "falsify_receipt_id": row["falsify_receipt_id"] or None,
        "monkey_bound_capped": bool(row["monkey_bound_capped"]),
        "residual_check_surface": _jload(row["residual_surface_json"], []),
        "snapshot": _jload(row["snapshot_json"], {}),
        "launch_blocked": launch_blocked,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "closed_at": row["closed_at"],
    }
    if include_receipts:
        rrows = s.q("SELECT * FROM oofda_receipts WHERE cycle_id=? ORDER BY seq ASC", (row["id"],))
        out["receipts"] = [_receipt_view(r) for r in rrows]
    return out


def _mirror_ledger(project, actor, phase, cycle_id, receipt_id, receipt_hash, summary, evidence, verdict=""):
    """Best-effort mirror of committed OOFDA receipts into Switchboard's Verified Ledger."""
    try:
        kind = "verdict" if phase in ("FALSIFY", "DONE", "ABORTED", "CAPPED", "OVERRIDDEN") else "checkpoint"
        vstate = "verified" if phase in ("FALSIFY", "DECIDE", "ACT", "DONE", "ABORTED", "CAPPED", "OVERRIDDEN") else "confirmed"
        vledger.append_entry(
            scope=f"oofda_{project}",
            entry_type=kind,
            key=f"{cycle_id}:{phase}",
            value={
                "cycle_id": cycle_id,
                "receipt_id": receipt_id,
                "receipt_hash": receipt_hash,
                "phase": phase,
                "verdict": verdict or None,
                "summary": summary[:400],
                "evidence_keys": sorted(evidence.keys()) if isinstance(evidence, dict) else [],
            },
            actor=actor or "owner",
            verification=vstate,
            summary=f"OOFDA {cycle_id} {phase} ({receipt_id}): {summary[:180]}",
        )
    except Exception:
        pass


def verify_stopcap_receipt_file(path):
    """Fail-closed verifier for `monkey_bound_audit_stopcap_receipt_v1` JSON files (zero prose trust)."""
    p = os.path.abspath(os.path.expanduser(str(path or "").strip()))
    if not p or not os.path.isfile(p):
        raise PermissionError(f"stopcap receipt file does not exist: {path!r}")
    if os.path.getsize(p) == 0:
        raise PermissionError(f"stopcap receipt file is empty: {p}")
    try:
        with open(p, "rb") as f:
            raw_bytes = f.read()
        doc = json.loads(raw_bytes.decode("utf-8"))
    except Exception as e:
        raise PermissionError(f"stopcap receipt JSON unreadable ({p}): {e}") from e
    if not isinstance(doc, dict):
        raise PermissionError(f"stopcap receipt must be a JSON object: {p}")
    if doc.get("schema") != STOPCAP_SCHEMA:
        raise PermissionError(f"stopcap receipt schema mismatch: expected {STOPCAP_SCHEMA!r}, got {doc.get('schema')!r}")
    if doc.get("certifies_zero_unknowns") is not False:
        raise PermissionError("stopcap receipt must have certifies_zero_unknowns=false")
    decision = doc.get("decision")
    if decision not in STOPCAP_VALID_DECISIONS:
        raise PermissionError(f"invalid stopcap receipt decision: {decision!r}")
    capped = doc.get("monkey_bound_capped")
    if not isinstance(capped, bool):
        raise PermissionError("stopcap receipt monkey_bound_capped must be boolean")
    if decision == "SEAL_WITH_AIRLOCK_RESIDUAL_FLAG" and not capped:
        raise PermissionError("SEAL_WITH_AIRLOCK_RESIDUAL_FLAG requires monkey_bound_capped=true")
    if decision != "SEAL_WITH_AIRLOCK_RESIDUAL_FLAG" and capped:
        raise PermissionError("non-seal stopcap decision cannot set monkey_bound_capped=true")
    surface = doc.get("residual_check_surface")
    if not isinstance(surface, list):
        raise PermissionError("stopcap receipt residual_check_surface must be a list")
    if decision == "SEAL_WITH_AIRLOCK_RESIDUAL_FLAG" and len(surface) == 0:
        raise PermissionError("SEAL_WITH_AIRLOCK_RESIDUAL_FLAG requires non-empty residual_check_surface")
    claimed = doc.get("receipt_sha256")
    if not isinstance(claimed, str) or len(claimed) != 64 or any(c not in "0123456789abcdef" for c in claimed):
        raise PermissionError("stopcap receipt has invalid receipt_sha256 format")
    body = {k: v for k, v in doc.items() if k not in ("receipt_sha256", "airlock_envelope_tag")}
    recomputed = _sha256_bytes(_canonical(body).encode("utf-8"))
    if recomputed != claimed:
        raise PermissionError(
            f"stopcap receipt_sha256 mismatch (claimed={claimed[:16]}, computed={recomputed[:16]})"
        )
    compact_surface = []
    for item in surface[:16]:
        if isinstance(item, dict):
            compact_surface.append({
                "id": str(item.get("id") or "")[:64],
                "severity": str(item.get("severity") or "")[:16],
                "surface": str(item.get("surface") or "")[:160],
                "summary": str(item.get("summary") or "")[:200],
            })
        elif isinstance(item, str) and item.strip():
            compact_surface.append({"summary": item.strip()[:200]})
    return {
        "path": p,
        "file_sha256": _sha256_bytes(raw_bytes),
        "schema": STOPCAP_SCHEMA,
        "target": str(doc.get("target") or ""),
        "decision": decision,
        "monkey_bound_capped": capped,
        "certifies_zero_unknowns": False,
        "receipt_sha256": claimed,
        "residual_surface_count": len(surface),
        "residual_check_surface": compact_surface,
    }


def _as_list(val):
    if val is None or val == "":
        return []
    if isinstance(val, (list, tuple)):
        return list(val)
    return [val]


def _verify_falsify_evidence(s, project, evidence):
    """Verify mechanical S=0 falsification evidence from disk/hub tables (fail-closed, zero prose trust)."""
    if not isinstance(evidence, dict):
        raise PermissionError("FALSIFY requires a structured evidence object with host-verified mechanical proof")

    verified = {}
    checks_passed = 0

    # 1. Host-verified `sb attest` receipts (`att-xxxxxxxx` in SQLite `attests` table).
    att_ids = []
    for raw in _as_list(evidence.get("attest_id")) + _as_list(evidence.get("attest_ids")):
        aid = str(raw or "").strip()
        if aid:
            att_ids.append(aid)
    if att_ids:
        att_out = []
        now_s = epoch(now())
        for aid in att_ids:
            if not ATTEST_ID_RX.match(aid):
                raise PermissionError(f"invalid attest receipt format: {aid!r} (expected att-xxxxxxxx)")
            try:
                row = s.one("SELECT id, agent, project, at, claim, ok, checks, failed FROM attests WHERE id=?", (aid,))
            except Exception:
                row = None
            if not row:
                raise PermissionError(f"attest receipt not found in hub ledger: {aid}")
            if not row["ok"] or int(row["failed"] or 0) > 0:
                raise PermissionError(f"attest receipt {aid} did not pass (ok={row['ok']}, failed={row['failed']})")
            rproj = row.get("project") or ""
            if rproj and project and rproj != project and rproj != "switchboard":
                raise PermissionError(f"attest receipt {aid} belongs to project {rproj!r}, not {project!r}")
            age = now_s - epoch(row.get("at"))
            if age > claims.RECEIPT_S:
                raise PermissionError(f"attest receipt {aid} expired ({int(age)}s > {claims.RECEIPT_S}s)")
            att_out.append({
                "id": aid,
                "agent": row.get("agent") or "",
                "project": rproj,
                "at": row.get("at") or "",
                "checks": int(row.get("checks") or 0),
                "claim": str(row.get("claim") or "")[:200],
            })
            checks_passed += 1
        verified["attests"] = att_out

    # 2. Host-verified nogood-bank file check(s) (must exist, non-empty, valid JSON if .json).
    ng_paths = []
    for raw in _as_list(evidence.get("nogood_check")) + _as_list(evidence.get("nogood_paths")):
        p = str(raw or "").strip()
        if p:
            ng_paths.append(p)
    if ng_paths:
        ng_out = []
        for raw_p in ng_paths:
            p = os.path.abspath(os.path.expanduser(raw_p))
            if not os.path.isfile(p):
                raise PermissionError(f"nogood bank file not found: {raw_p!r}")
            sha, size = _sha256_file(p)
            if size <= 0:
                raise PermissionError(f"nogood bank file is empty: {p}")
            entry = {"path": p, "bytes": size, "sha256": sha}
            if p.lower().endswith(".json"):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        parsed = json.loads(f.read())
                except Exception as e:
                    raise PermissionError(f"nogood bank JSON invalid ({p}): {e}") from e
                if isinstance(parsed, list):
                    entry["nogood_count"] = len(parsed)
                elif isinstance(parsed, dict):
                    for k in ("nogoods", "killed", "entries", "items"):
                        if isinstance(parsed.get(k), list):
                            entry["nogood_count"] = len(parsed[k])
                            break
                    else:
                        entry["nogood_count"] = len(parsed)
            ng_out.append(entry)
            checks_passed += 1
        verified["nogood_checks"] = ng_out

    # 3. Host-verified artifact/evidence files (optional expected sha256 pin checked byte-for-byte).
    efiles = _as_list(evidence.get("evidence_files")) + _as_list(evidence.get("files"))
    if efiles:
        f_out = []
        for item in efiles:
            if isinstance(item, dict):
                raw_p = str(item.get("path") or "").strip()
                exp_sha = str(item.get("sha256") or "").strip().lower()
            else:
                raw_p = str(item or "").strip()
                exp_sha = ""
            if not raw_p:
                raise PermissionError("evidence file entry is missing path")
            p = os.path.abspath(os.path.expanduser(raw_p))
            if not os.path.isfile(p):
                raise PermissionError(f"evidence file not found: {raw_p!r}")
            sha, size = _sha256_file(p)
            if size <= 0:
                raise PermissionError(f"evidence file is empty: {p}")
            if exp_sha:
                if not HEX_SHA_RX.match(exp_sha):
                    raise PermissionError(f"invalid expected sha256 pin for {p}: {exp_sha!r}")
                if not sha.startswith(exp_sha):
                    raise PermissionError(
                        f"evidence file sha256 mismatch for {p}: expected {exp_sha}, got {sha[:len(exp_sha)]}"
                    )
            f_out.append({"path": p, "bytes": size, "sha256": sha})
            checks_passed += 1
        verified["files"] = f_out

    # 4. Host-verified Monkey-Bound stop-cap receipt (`monkey_bound_audit_stopcap_receipt_v1`).
    sc_path = str(evidence.get("stopcap_receipt") or "").strip()
    if sc_path:
        sc = verify_stopcap_receipt_file(sc_path)
        verified["stopcap_receipt"] = sc
        checks_passed += 1

    # Optional explicit residual surface strings (only meaningful alongside verified mechanical evidence).
    extra_surface = []
    for raw in _as_list(evidence.get("residual_check_surface")):
        if isinstance(raw, dict):
            extra_surface.append({
                "id": str(raw.get("id") or "")[:64],
                "severity": str(raw.get("severity") or "")[:16],
                "surface": str(raw.get("surface") or "")[:160],
                "summary": str(raw.get("summary") or "")[:200],
            })
        elif isinstance(raw, str) and raw.strip():
            extra_surface.append({"summary": raw.strip()[:200]})
    if extra_surface:
        verified["residual_check_surface"] = extra_surface[:16]

    if checks_passed < 1:
        raise PermissionError(
            "FALSIFY refused (fail-closed, zero prose trust): provide at least one host-verified check "
            "(--attest att-xxxxxxxx | --nogood-check PATH | --file PATH | --stopcap-receipt PATH)"
        )
    verified["checks_passed"] = checks_passed
    return verified


def render_trigger_block(cycle):
    """Render deterministic `[SB-OOFDA-TRIGGERED]` context block injected when Owner types OOFDA."""
    cid = cycle["id"]
    proj = cycle["project"]
    snap = cycle.get("snapshot") or {}
    live_n = int(snap.get("live_jobs_count") or 0)
    qcounts = snap.get("queue_counts") or {}
    qstr = ", ".join(f"{k}={v}" for k, v in sorted(qcounts.items())) if qcounts else "empty"
    return (
        f"{MARKER} Deterministic OOFDA phase gate ARMED on project `{proj}` "
        f"(cycle `{cid}`, receipt `{cycle['last_receipt_id']}`, phase=`{cycle['phase']}`, next=`{cycle['next_phase']}`).\n"
        f"- Gate rule: **Observe -> Orient -> Falsify -> Decide -> Act** (Boyd OODA + Popperian S=0 falsification strictly BEFORE Decide/Act).\n"
        f"- Live jobs preserved untouched (`{live_n}` active); queue snapshot: `{qstr}`. New impulsive `sb run` / `sb queue add|start|resume` launches on `{proj}` are deterministically BLOCKED (409) until `FALSIFY` passes and `DECIDE -> ACT` is reached.\n"
        f"- Required monotonic steps:\n"
        f"  1. `sb oofda observe {cid} --summary '<actual live queue/job/vault state>'`\n"
        f"  2. `sb oofda orient {cid} --summary '<candidate plan / hypothesis to test>'`\n"
        f"  3. `sb oofda falsify {cid} --verdict survived|falsified|monkey_bound_cap --summary '<S=0 test>' (--attest att-... | --nogood-check PATH | --file PATH | --stopcap-receipt PATH)`\n"
        f"  4. `sb oofda decide {cid} --summary '<bounded decision after falsification survived>'`\n"
        f"  5. `sb oofda act {cid} --summary '<bounded action scope>'` (then `sb oofda done {cid}` when complete)."
    )


def trigger(
    hub_or_store,
    project,
    *,
    agent="",
    triggered_by="owner",
    source="api",
    text="",
    prompt_hash="",
    force_new=False,
):
    """Deterministically arm an OOFDA cycle on `project` (idempotent on `(project, prompt_hash)`)."""
    if not project:
        raise ValueError("project is required")
    s = _store(hub_or_store)
    _ensure_tables(s)
    clean_text = (text or "").strip()[:1000]
    ph = (prompt_hash or "").strip()[:64] or (prompt_digest(clean_text) if clean_text else "")

    with _LOCK:
        if ph:
            existing = s.one(
                "SELECT * FROM oofda_cycles WHERE project=? AND prompt_hash=? ORDER BY created_at DESC LIMIT 1",
                (project, ph),
            )
            if existing:
                view = _cycle_view(s, existing, include_receipts=True)
                return {"cycle": view, "duplicate": True, "injection_text": render_trigger_block(view)}

        if not force_new:
            cur_open = s.one(
                "SELECT * FROM oofda_cycles WHERE project=? AND state='ACTIVE' AND phase='TRIGGERED' "
                "ORDER BY created_at DESC LIMIT 1",
                (project,),
            )
            if cur_open:
                view = _cycle_view(s, cur_open, include_receipts=True)
                return {"cycle": view, "duplicate": False, "reused_armed": True, "injection_text": render_trigger_block(view)}

        ts = now()
        cid = new_id("oofda")
        rid = _new_receipt_id()
        snap = _project_snapshot(s, project)
        summary = f"OOFDA triggered ({source}) by {triggered_by}" + (f": {clean_text[:160]}" if clean_text else "")
        ev = {"source": source, "prompt_hash": ph, "snapshot": snap}
        rec = {
            "id": rid,
            "cycle_id": cid,
            "project": project,
            "seq": 1,
            "phase": "TRIGGERED",
            "actor": triggered_by or "owner",
            "verdict": "",
            "summary": summary,
            "evidence": ev,
            "prev_hash": GENESIS_HASH,
            "created_at": ts,
        }
        rhash = _compute_receipt_hash(rec)

        with s.tx():
            s.x(
                "INSERT INTO oofda_cycles("
                "id, project, agent, triggered_by, trigger_source, trigger_text, prompt_hash, "
                "state, phase, seq, last_receipt_id, last_hash, falsify_ok, falsify_verdict, falsify_receipt_id, "
                "monkey_bound_capped, residual_surface_json, snapshot_json, created_at, updated_at, closed_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid, project, agent or "", triggered_by or "owner", source or "api", clean_text, ph,
                    ACTIVE_STATE, "TRIGGERED", 1, rid, rhash, 0, "", "",
                    0, "[]", json.dumps(snap), ts, ts, None,
                ),
            )
            s.x(
                "INSERT INTO oofda_receipts("
                "id, cycle_id, project, seq, phase, actor, verdict, summary, evidence_json, prev_hash, receipt_hash, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid, cid, project, 1, "TRIGGERED", triggered_by or "owner", "",
                    summary, json.dumps(ev), GENESIS_HASH, rhash, ts,
                ),
            )

        s.set_setting(SETTING_LAST, {
            "cycle_id": cid, "project": project, "agent": agent or None,
            "receipt_id": rid, "source": source, "at": ts,
        })
        s.event(agent or "owner", "system", f"OOFDA triggered on {project}: {cid} ({rid}, source={source})")
        _mirror_ledger(project, triggered_by or "owner", "TRIGGERED", cid, rid, rhash, summary, ev)
        row = s.one("SELECT * FROM oofda_cycles WHERE id=?", (cid,))
        view = _cycle_view(s, row, include_receipts=True)
        return {"cycle": view, "duplicate": False, "injection_text": render_trigger_block(view)}


def advance(
    hub_or_store,
    cycle_id,
    phase,
    *,
    summary="",
    actor="owner",
    verdict="",
    evidence=None,
    close=False,
    project_scope=None,
):
    """Advance an OOFDA cycle strictly one phase forward along TRIGGERED -> OBSERVE -> ORIENT -> FALSIFY -> DECIDE -> ACT -> DONE."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    target = str(phase or "").strip().upper()
    if target not in ("OBSERVE", "ORIENT", "FALSIFY", "DECIDE", "ACT", "DONE"):
        raise ValueError(f"unsupported OOFDA phase {phase!r}; expected OBSERVE, ORIENT, FALSIFY, DECIDE, ACT, or DONE")
    clean_summary = (summary or "").strip()
    if not clean_summary:
        raise ValueError(f"OOFDA phase {target} requires a non-empty summary")
    if len(clean_summary) > 4000:
        clean_summary = clean_summary[:3997] + "..."

    with _LOCK:
        row = s.one("SELECT * FROM oofda_cycles WHERE id=?", (cycle_id,))
        if not row:
            raise LookupError(f"OOFDA cycle not found: {cycle_id}")
        proj = row["project"]
        if project_scope and project_scope != proj:
            raise PermissionError(f"OOFDA cycle {cycle_id} belongs to project {proj!r}, not {project_scope!r}")
        if row["state"] != ACTIVE_STATE:
            raise PermissionError(
                f"OOFDA cycle {cycle_id} is closed (state={row['state']}, phase={row['phase']}); "
                "start a new OOFDA cycle for new work"
            )

        cur_phase = row["phase"]
        expected = NEXT_PHASE.get(cur_phase)
        if target != expected:
            if target in ("DECIDE", "ACT") and not row["falsify_ok"]:
                raise PermissionError(
                    f"OOFDA invariant violation on {cycle_id}: cannot enter {target} from {cur_phase} "
                    f"before verified S=0 FALSIFY completes (next required phase: {expected})"
                )
            raise PermissionError(
                f"OOFDA monotonic order violation on {cycle_id}: current phase is {cur_phase}, "
                f"expected next phase {expected} (got {target})"
            )

        new_state = ACTIVE_STATE
        falsify_ok = int(row["falsify_ok"] or 0)
        falsify_verdict = row["falsify_verdict"] or ""
        falsify_rid = row["falsify_receipt_id"] or ""
        capped_flag = int(row["monkey_bound_capped"] or 0)
        residual_surface = _jload(row["residual_surface_json"], [])
        clean_verdict = ""
        ev_recorded = {}

        if target == "OBSERVE":
            snap = _project_snapshot(s, proj)
            ev_recorded = {"snapshot": snap}
            if isinstance(evidence, dict) and evidence.get("notes"):
                ev_recorded["notes"] = str(evidence["notes"])[:1000]
        elif target == "ORIENT":
            ev_recorded = {}
            if isinstance(evidence, dict):
                if evidence.get("hypothesis"):
                    ev_recorded["hypothesis"] = str(evidence["hypothesis"])[:1000]
                if evidence.get("candidate_action"):
                    ev_recorded["candidate_action"] = str(evidence["candidate_action"])[:1000]
        elif target == "FALSIFY":
            clean_verdict = str(verdict or "").strip().upper()
            if clean_verdict not in FALSIFY_VERDICTS:
                raise ValueError(
                    f"OOFDA FALSIFY requires --verdict in {sorted(FALSIFY_VERDICTS)} (got {verdict!r})"
                )
            verified = _verify_falsify_evidence(s, proj, evidence or {})
            ev_recorded = verified
            if clean_verdict == "SURVIVED":
                falsify_ok = 1
                falsify_verdict = "SURVIVED"
            elif clean_verdict == "FALSIFIED":
                falsify_ok = 0
                falsify_verdict = "FALSIFIED"
                new_state = "ABORTED"
            elif clean_verdict == "MONKEY_BOUND_CAP":
                falsify_ok = 0
                falsify_verdict = "MONKEY_BOUND_CAP"
                capped_flag = 1
                new_state = "CAPPED"
                sc = verified.get("stopcap_receipt") or {}
                surf = sc.get("residual_check_surface") or verified.get("residual_check_surface") or []
                if not surf:
                    raise PermissionError(
                        "MONKEY_BOUND_CAP requires a verified stopcap_receipt with non-empty residual_check_surface "
                        "or explicit residual_check_surface items alongside verified mechanical evidence"
                    )
                residual_surface = surf
        elif target == "DECIDE":
            if not falsify_ok or falsify_verdict != "SURVIVED":
                raise PermissionError(
                    f"OOFDA invariant violation: DECIDE requires FALSIFY verdict=SURVIVED (got {falsify_verdict!r})"
                )
            ev_recorded = {"falsify_receipt_id": falsify_rid}
        elif target == "ACT":
            if not falsify_ok or falsify_verdict != "SURVIVED":
                raise PermissionError(
                    f"OOFDA invariant violation: ACT requires FALSIFY verdict=SURVIVED (got {falsify_verdict!r})"
                )
            ev_recorded = {"falsify_receipt_id": falsify_rid}
            if close:
                new_state = "DONE"
        elif target == "DONE":
            if not falsify_ok or falsify_verdict != "SURVIVED":
                raise PermissionError("OOFDA DONE requires completed FALSIFY(SURVIVED) -> DECIDE -> ACT")
            ev_recorded = {"falsify_receipt_id": falsify_rid}
            new_state = "DONE"

        ts = now()
        nxt_seq = int(row["seq"]) + 1
        rid = _new_receipt_id()
        prev_hash = row["last_hash"]
        rec = {
            "id": rid,
            "cycle_id": cycle_id,
            "project": proj,
            "seq": nxt_seq,
            "phase": target,
            "actor": actor or "owner",
            "verdict": clean_verdict,
            "summary": clean_summary,
            "evidence": ev_recorded,
            "prev_hash": prev_hash,
            "created_at": ts,
        }
        rhash = _compute_receipt_hash(rec)
        if target == "FALSIFY":
            falsify_rid = rid
        closed_at = ts if new_state != ACTIVE_STATE else None

        with s.tx():
            s.x(
                "INSERT INTO oofda_receipts("
                "id, cycle_id, project, seq, phase, actor, verdict, summary, evidence_json, prev_hash, receipt_hash, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid, cycle_id, proj, nxt_seq, target, actor or "owner", clean_verdict,
                    clean_summary, json.dumps(ev_recorded), prev_hash, rhash, ts,
                ),
            )
            s.x(
                "UPDATE oofda_cycles SET state=?, phase=?, seq=?, last_receipt_id=?, last_hash=?, "
                "falsify_ok=?, falsify_verdict=?, falsify_receipt_id=?, monkey_bound_capped=?, "
                "residual_surface_json=?, updated_at=?, closed_at=? WHERE id=?",
                (
                    new_state, target, nxt_seq, rid, rhash,
                    falsify_ok, falsify_verdict, falsify_rid, capped_flag,
                    json.dumps(residual_surface), ts, closed_at, cycle_id,
                ),
            )

        s.event(
            actor or "owner",
            "system",
            f"OOFDA {cycle_id} -> {target}"
            + (f" ({clean_verdict})" if clean_verdict else "")
            + f" [state={new_state}, receipt={rid}]",
        )
        _mirror_ledger(proj, actor or "owner", target, cycle_id, rid, rhash, clean_summary, ev_recorded, clean_verdict)
        updated = s.one("SELECT * FROM oofda_cycles WHERE id=?", (cycle_id,))
        rrow = s.one("SELECT * FROM oofda_receipts WHERE id=?", (rid,))
        return {"cycle": _cycle_view(s, updated, include_receipts=True), "receipt": _receipt_view(rrow)}


def override_cycle(hub_or_store, cycle_id, reason, *, actor="owner"):
    """Owner-only break-glass: close/release an active OOFDA cycle with an immutable audit receipt."""
    if actor != "owner":
        raise PermissionError("only the owner may override/cancel an active OOFDA gate")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("override reason is required")
    s = _store(hub_or_store)
    _ensure_tables(s)
    with _LOCK:
        row = s.one("SELECT * FROM oofda_cycles WHERE id=?", (cycle_id,))
        if not row:
            raise LookupError(f"OOFDA cycle not found: {cycle_id}")
        if row["state"] != ACTIVE_STATE:
            raise PermissionError(f"OOFDA cycle {cycle_id} is already closed (state={row['state']})")
        ts = now()
        nxt_seq = int(row["seq"]) + 1
        rid = _new_receipt_id()
        prev_hash = row["last_hash"]
        ev = {"override_reason": clean_reason, "from_phase": row["phase"]}
        rec = {
            "id": rid,
            "cycle_id": cycle_id,
            "project": row["project"],
            "seq": nxt_seq,
            "phase": "OVERRIDDEN",
            "actor": "owner",
            "verdict": "OWNER_OVERRIDE",
            "summary": f"Owner override: {clean_reason}",
            "evidence": ev,
            "prev_hash": prev_hash,
            "created_at": ts,
        }
        rhash = _compute_receipt_hash(rec)
        with s.tx():
            s.x(
                "INSERT INTO oofda_receipts("
                "id, cycle_id, project, seq, phase, actor, verdict, summary, evidence_json, prev_hash, receipt_hash, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid, cycle_id, row["project"], nxt_seq, "OVERRIDDEN", "owner", "OWNER_OVERRIDE",
                    rec["summary"], json.dumps(ev), prev_hash, rhash, ts,
                ),
            )
            s.x(
                "UPDATE oofda_cycles SET state='OVERRIDDEN', seq=?, last_receipt_id=?, last_hash=?, "
                "updated_at=?, closed_at=? WHERE id=?",
                (nxt_seq, rid, rhash, ts, ts, cycle_id),
            )
        s.event("owner", "system", f"OOFDA {cycle_id} overridden by owner ({rid}): {clean_reason[:160]}")
        _mirror_ledger(row["project"], "owner", "OVERRIDDEN", cycle_id, rid, rhash, rec["summary"], ev, "OWNER_OVERRIDE")
        updated = s.one("SELECT * FROM oofda_cycles WHERE id=?", (cycle_id,))
        rrow = s.one("SELECT * FROM oofda_receipts WHERE id=?", (rid,))
        return {"cycle": _cycle_view(s, updated, include_receipts=True), "receipt": _receipt_view(rrow)}


def active_cycles(hub_or_store, project):
    """Return all ACTIVE OOFDA cycles for `project` (newest first)."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    rows = s.q(
        "SELECT * FROM oofda_cycles WHERE project=? AND state='ACTIVE' ORDER BY created_at DESC",
        (project,),
    )
    return [_cycle_view(s, r, include_receipts=False) for r in rows]


def check_launch_gate(hub_or_store, project, *, action="launch", actor="owner"):
    """Fail-closed launch gate enforced on new `sb run`, `sb queue add`, `sb queue start`, `sb queue resume`.

    Never interrupts or kills already-running jobs. Blocks new impulsive launches whenever:
    - An ACTIVE OOFDA cycle exists on `project` whose phase != 'ACT' or `falsify_ok != 1`, OR
    - `project_policy(project)['require_oofda']` is True and no ACTIVE cycle is in phase 'ACT' with `falsify_ok == 1`.
    """
    if not project:
        return {"allowed": True, "cycle_id": None, "falsify_receipt_id": None}
    s = _store(hub_or_store)
    _ensure_tables(s)
    rows = s.q(
        "SELECT * FROM oofda_cycles WHERE project=? AND state='ACTIVE' ORDER BY created_at DESC",
        (project,),
    )
    blocking = [r for r in rows if r["phase"] != "ACT" or not int(r["falsify_ok"] or 0)]
    if blocking:
        b = blocking[0]
        nxt = NEXT_PHASE.get(b["phase"], "OBSERVE")
        raise PermissionError(
            f"OOFDA gate active on project {project!r} (cycle {b['id']}, phase={b['phase']}, next={nxt}): "
            f"{action} blocked until Observe -> Orient -> Falsify (verified S=0 evidence) -> Decide -> Act completes. "
            "Existing live jobs are untouched."
        )
    ready = [r for r in rows if r["phase"] == "ACT" and int(r["falsify_ok"] or 0) == 1]
    if ready:
        return {
            "allowed": True,
            "cycle_id": ready[0]["id"],
            "falsify_receipt_id": ready[0]["falsify_receipt_id"] or None,
        }
    pol = project_policy(s, project)
    if pol["require_oofda"]:
        raise PermissionError(
            f"OOFDA strict mode active on project {project!r}: {action} requires an active OOFDA cycle "
            "completed through Observe -> Orient -> Falsify (verified S=0) -> Decide -> Act (`sb oofda trigger`)."
        )
    return {"allowed": True, "cycle_id": None, "falsify_receipt_id": None}


def verify_cycle(hub_or_store, cycle_id):
    """Independently verify an OOFDA cycle's full SHA-256 hash chain and monotonic phase order (fail-closed)."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    row = s.one("SELECT * FROM oofda_cycles WHERE id=?", (cycle_id,))
    if not row:
        raise LookupError(f"OOFDA cycle not found: {cycle_id}")
    rrows = s.q("SELECT * FROM oofda_receipts WHERE cycle_id=? ORDER BY seq ASC", (cycle_id,))
    errors = []
    prev_h = GENESIS_HASH
    prev_phase = None
    saw_falsify_survived = False
    for idx, r in enumerate(rrows, 1):
        if int(r["seq"]) != idx:
            errors.append(f"seq gap at index {idx}: got {r['seq']}")
        if r["prev_hash"] != prev_h:
            errors.append(f"prev_hash mismatch at seq {idx} ({r['id']})")
        ev = _jload(r["evidence_json"], {})
        expected_h = _compute_receipt_hash({
            "id": r["id"],
            "cycle_id": r["cycle_id"],
            "project": r["project"],
            "seq": int(r["seq"]),
            "phase": r["phase"],
            "actor": r["actor"],
            "verdict": r["verdict"] or "",
            "summary": r["summary"],
            "evidence": ev,
            "prev_hash": r["prev_hash"],
            "created_at": r["created_at"],
        })
        if r["receipt_hash"] != expected_h:
            errors.append(f"receipt_hash mismatch at seq {idx} ({r['id']})")
        ph = r["phase"]
        if idx == 1:
            if ph != "TRIGGERED":
                errors.append(f"seq 1 must be TRIGGERED, got {ph}")
        elif ph != "OVERRIDDEN":
            exp = NEXT_PHASE.get(prev_phase)
            if ph != exp:
                errors.append(f"non-monotonic transition at seq {idx}: {prev_phase} -> {ph} (expected {exp})")
            if ph == "FALSIFY" and (r["verdict"] or "") == "SURVIVED":
                if not int(ev.get("checks_passed") or 0):
                    errors.append(f"FALSIFY receipt {r['id']} lacks verified mechanical checks")
                else:
                    saw_falsify_survived = True
            if ph in ("DECIDE", "ACT", "DONE") and not saw_falsify_survived:
                errors.append(f"phase {ph} reached at seq {idx} without verified FALSIFY(SURVIVED)")
        prev_h = r["receipt_hash"]
        prev_phase = ph
    if rrows:
        if row["last_hash"] != prev_h:
            errors.append("cycle last_hash does not match final receipt hash")
        if int(row["seq"]) != len(rrows):
            errors.append(f"cycle seq ({row['seq']}) != receipt count ({len(rrows)})")
    else:
        errors.append("cycle has zero receipts")
    return {
        "cycle_id": cycle_id,
        "valid": len(errors) == 0,
        "checked_receipts": len(rrows),
        "state": row["state"],
        "phase": row["phase"],
        "falsify_ok": bool(row["falsify_ok"]),
        "errors": errors,
    }


def get_cycle(hub_or_store, cycle_id):
    """Return full cycle view including ordered receipts and live chain verification."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    row = s.one("SELECT * FROM oofda_cycles WHERE id=?", (cycle_id,))
    if not row:
        raise LookupError(f"OOFDA cycle not found: {cycle_id}")
    return {
        "cycle": _cycle_view(s, row, include_receipts=True),
        "verification": verify_cycle(s, cycle_id),
    }


def list_cycles(hub_or_store, project=None, *, include_all=False, limit=30):
    """List OOFDA cycles and launch-gate status (optionally filtered to one project)."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    lim = max(1, min(int(limit or 30), 200))
    clauses = []
    params = []
    if project:
        clauses.append("project=?")
        params.append(project)
    if not include_all:
        clauses.append("state='ACTIVE'")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = s.q(f"SELECT * FROM oofda_cycles {where} ORDER BY updated_at DESC LIMIT ?", (*params, lim))
    cycles = [_cycle_view(s, r, include_receipts=False) for r in rows]
    gate = None
    if project:
        try:
            g = check_launch_gate(s, project, action="status")
            gate = {"blocked": False, **g, **project_policy(s, project)}
        except PermissionError as e:
            gate = {"blocked": True, "reason": str(e), **project_policy(s, project)}
    return {
        "project": project,
        "cycles": cycles,
        "gate": gate,
        "last_trigger": s.setting(SETTING_LAST),
    }


def airlock_evidence(hub_or_store, src_project, body=""):
    """Hub-verified OOFDA receipt & Monkey-Bound cap metadata for Cross-Project Airlock (zero prose trust)."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    out = {
        "verified_receipt": None,
        "unverified_refs": [],
        "monkey_bound_capped": False,
        "residual_check_surface": [],
    }
    cited = RECEIPT_ID_RX.findall(body or "")
    for rid in dict.fromkeys(cited):
        r = s.one("SELECT * FROM oofda_receipts WHERE id=?", (rid,))
        if r and (not src_project or r["project"] == src_project):
            v = verify_cycle(s, r["cycle_id"])
            if v["valid"]:
                cyc = s.one("SELECT * FROM oofda_cycles WHERE id=?", (r["cycle_id"],))
                out["verified_receipt"] = {
                    "id": rid,
                    "cycle_id": r["cycle_id"],
                    "phase": r["phase"],
                    "verdict": r["verdict"] or None,
                    "falsify_ok": bool(cyc["falsify_ok"]) if cyc else False,
                }
                if cyc and int(cyc["monkey_bound_capped"] or 0):
                    out["monkey_bound_capped"] = True
                    out["residual_check_surface"] = _jload(cyc["residual_surface_json"], [])
                break
        out["unverified_refs"].append(rid)

    if src_project and not out["monkey_bound_capped"]:
        # Also surface an explicitly cited cycle id if it was Monkey-Bound capped.
        for cid in dict.fromkeys(CYCLE_ID_RX.findall(body or "")):
            cyc = s.one("SELECT * FROM oofda_cycles WHERE id=? AND project=?", (cid, src_project))
            if cyc and int(cyc["monkey_bound_capped"] or 0):
                v = verify_cycle(s, cid)
                if v["valid"]:
                    out["monkey_bound_capped"] = True
                    out["residual_check_surface"] = _jload(cyc["residual_surface_json"], [])
                    if not out["verified_receipt"]:
                        out["verified_receipt"] = {
                            "id": cyc["last_receipt_id"],
                            "cycle_id": cid,
                            "phase": cyc["phase"],
                            "verdict": cyc["falsify_verdict"] or None,
                            "falsify_ok": bool(cyc["falsify_ok"]),
                        }
                    break
    return out


def capture_oofda_from_transcript(hub_or_store, project, path, provider, *, agent_id="", limit=6):
    """Auto-capture owner `OOFDA` triggers typed directly into terminals without hooks (idempotent)."""
    if not project or not path:
        return []
    s = _store(hub_or_store)
    _ensure_tables(s)
    chat = transcript.read_chat(path, provider, limit=limit)
    seen = dict(s.setting(SETTING_SEEN, {}) or {})
    triggered = []
    dirty = False
    for ent in chat.get("entries") or []:
        if ent.get("role") != "user":
            continue
        raw = (ent.get("text") or "").strip()
        if not raw:
            continue
        for frm, _is_reply, body in transcript.senders(raw):
            if frm is not None:
                continue
            body = (body or "").strip()
            if not matches_oofda_trigger(body):
                continue
            ph = prompt_digest(body)
            sk = f"{project}:{ph}"
            if sk in seen:
                continue
            res = trigger(
                s, project, agent=agent_id, triggered_by="owner",
                source="transcript", text=body, prompt_hash=ph,
            )
            seen[sk] = res["cycle"]["id"]
            dirty = True
            if not res.get("duplicate"):
                triggered.append(res["cycle"])
    if dirty:
        if len(seen) > 400:
            for k in list(seen.keys())[:-300]:
                seen.pop(k, None)
        s.set_setting(SETTING_SEEN, seen)
    return triggered
