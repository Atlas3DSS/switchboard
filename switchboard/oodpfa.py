"""Deterministic OODPFA (Observe -> Orient -> Decide -> Plan -> Falsify -> Act) trigger, fail-closed phase gate, and receipt ledger.

Operationalizes the 6-phase OODPFA loop with mandatory concrete PLAN strictly AFTER DECIDE and mandatory mechanical
Popperian S=0 FALSIFY strictly AFTER PLAN and strictly BEFORE ACT:
  TRIGGERED -> OBSERVE -> ORIENT -> DECIDE -> PLAN -> FALSIFY -> ACT -> DONE

Hard invariants (fail-closed, zero prose trust):
- Deterministic trigger: matches owner `OODPFA` prefix/token or canonical 6-phase phrase (with meta-question and
  negation/cancel guards, mirrored across PreInvocation/UserPromptSubmit hook, hub `send`, and transcript capture).
- Mandatory PLAN phase strictly AFTER DECIDE and strictly BEFORE FALSIFY: requires non-empty summary plus at least one
  concrete `--kill-gate` criterion or host-verified non-empty `--plan-file PATH[:SHA256]` (summary-only fails closed).
- Mandatory mechanical S=0 FALSIFY strictly AFTER PLAN and strictly BEFORE ACT: verdict in
  {SURVIVED, FALSIFIED, MONKEY_BOUND_CAP} backed by at least one host-verified check (`att-...`, nogood-bank file,
  pinned evidence file, or verified `monkey_bound_audit_stopcap_receipt_v1` JSON). Prose-only fails closed.
- Launch gate: while a project has an ACTIVE OODPFA cycle pre-ACT (or `plan_ok != 1` or `falsify_ok != 1`), Switchboard
  refuses new impulsive launches (`sb run` / `POST /api/jobs`, `sb chain add`, `sb queue add|start|resume`, `sb spawn`,
  `sb sweep`, `sb helper`) without killing or interrupting already-running jobs.
- Immutable terminal states: `FALSIFIED` -> `ABORTED` (permanently blocks `ACT`), `MONKEY_BOUND_CAP` -> `CAPPED`
  (records `residual_check_surface` for Airlock), `DONE`, and `OVERRIDDEN` (owner-only break-glass, never agents).
- Cryptographic hash chain: every transition issues a receipt `ood-<8hex>` chained via `prev_hash` -> `receipt_hash`
  (canonical SHA-256) and mirrors committed receipts into Switchboard's Verified Ledger (`switchboard/ledger.py`).
"""
import hashlib
import json
import os
import re
import secrets
import threading

from . import ledger as vledger, oofda, transcript
from .store import new_id, now

SCHEMA_CYCLE = "oodpfa_cycle_v1"
SCHEMA_RECEIPT = "oodpfa_phase_receipt_v1"

MARKER = "[SB-OODPFA-TRIGGERED]"
GENESIS_HASH = oofda.GENESIS_HASH

PHASES = ("OBSERVE", "ORIENT", "DECIDE", "PLAN", "FALSIFY", "ACT")
NEXT_PHASE = {
    "TRIGGERED": "OBSERVE",
    "OBSERVE": "ORIENT",
    "ORIENT": "DECIDE",
    "DECIDE": "PLAN",
    "PLAN": "FALSIFY",
    "FALSIFY": "ACT",
    "ACT": "DONE",
}
ACTIVE_STATE = oofda.ACTIVE_STATE
TERMINAL_STATES = oofda.TERMINAL_STATES
FALSIFY_VERDICTS = oofda.FALSIFY_VERDICTS

CYCLE_ID_RX = re.compile(r"\boodpfa-\d{10}-[0-9a-f]{6}\b")
RECEIPT_ID_RX = re.compile(r"\bood-[0-9a-f]{8}\b")

SETTING_POLICY = "oodpfa_policy"
SETTING_SEEN = "oodpfa_seen"
SETTING_LAST = "oodpfa_last_trigger"

_NON_OWNER_PREFIXES = oofda._NON_OWNER_PREFIXES + ("[SB-OODPFA",)

# Prefix trigger (case-insensitive, mirroring `ethnographic note` and `oofda`).
_PREFIX_TRIGGER_RX = re.compile(
    r"^\s*(?:[\[\(\"'*`]+\s*)?oodpfa(?=$|[\s:,\-\u2014.!\]\)\"'`])",
    re.I,
)
# Standalone all-caps `OODPFA` token anywhere in an owner prompt (excluding meta-questions/negations).
_CAPS_TOKEN_RX = re.compile(r"(?<![A-Za-z0-9_])OODPFA(?![A-Za-z0-9_])")
# Canonical 6-phase sequence phrase trigger (case-insensitive; tolerates owner's exact 'observer'/'falasify' spelling).
_PHRASE_TRIGGER_RX = re.compile(
    r"(?<![A-Za-z0-9_])observer?(?:[\s,>\-\u2192]+)orient(?:[\s,>\-\u2192]+)decide"
    r"(?:[\s,>\-\u2192]+)plan(?:[\s,>\-\u2192]+)fala?sify(?:[\s,>\-\u2192]+)act(?![A-Za-z0-9_])",
    re.I,
)
_META_QUESTION_RX = oofda._META_QUESTION_RX
_NEGATION_CTRL_RX = re.compile(
    r"\b(?:cancel|clear|override|disable|disarm|release|drop|turn\s+off|stop|exit|don't|dont|do\s+not|not|without|never)\b"
    r"(?:\s+\w+){0,3}\s+(?:oodpfa|observer?\s+orient\s+decide\s+plan\s+fala?sify\s+act)\b",
    re.I,
)

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS oodpfa_cycles (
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
  plan_ok INTEGER NOT NULL DEFAULT 0,
  plan_receipt_id TEXT NOT NULL DEFAULT '',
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
CREATE INDEX IF NOT EXISTS oodpfa_cycles_proj_state ON oodpfa_cycles(project, state, updated_at);
CREATE INDEX IF NOT EXISTS oodpfa_cycles_proj_hash ON oodpfa_cycles(project, prompt_hash);

CREATE TABLE IF NOT EXISTS oodpfa_receipts (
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
CREATE UNIQUE INDEX IF NOT EXISTS oodpfa_receipts_cycle_seq ON oodpfa_receipts(cycle_id, seq);
CREATE INDEX IF NOT EXISTS oodpfa_receipts_proj ON oodpfa_receipts(project, created_at);
"""


def _store(hub_or_store):
    return hub_or_store.s if hasattr(hub_or_store, "s") else hub_or_store


def init(store):
    """Create canonical OODPFA cycle and hash-chained receipt tables idempotently."""
    s = _store(store)
    with s.lock:
        s.db.executescript(SCHEMA)


def _ensure_tables(s):
    try:
        s.one("SELECT 1 FROM oodpfa_cycles LIMIT 1")
    except Exception:
        init(s)


def _new_receipt_id():
    return "ood-" + secrets.token_hex(4)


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
    return oofda._sha256_bytes(oofda._canonical(body).encode("utf-8"))


def prompt_digest(text):
    """Stable short digest over normalized owner prompt text for idempotent OODPFA trigger dedup."""
    norm = " ".join((text or "").strip().split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def matches_oodpfa_trigger(text):
    """True iff owner input deterministically invokes OODPFA mode (zero probabilistic guessing).

    Triggers on:
    1) Prefix `OODPFA` (case-insensitive): e.g. `OODPFA`, `oodpfa -- check queue`, `[OODPFA] ...`.
    2) Standalone all-caps `OODPFA` command token in an owner prompt, OR the canonical 6-phase sequence phrase
       (`observe[r] orient decide plan fal[a]sify act`), excluding meta-questions ending in `?` and explicit
       negation/cancellation phrases (`cancel OODPFA`, `disable OODPFA`, `don't use OODPFA`, etc.).
    Never triggers on agent/system envelopes, slash commands, already-tagged prompts, `OOFDA`, or Boyd's `OODA`.
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if MARKER in stripped or "[SB-OODPFA" in stripped:
        return False
    if stripped.startswith(_NON_OWNER_PREFIXES):
        return False
    if _PREFIX_TRIGGER_RX.match(stripped):
        return True
    if _CAPS_TOKEN_RX.search(stripped) or _PHRASE_TRIGGER_RX.search(stripped):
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
    """Return OODPFA policy dict for `project` (`require_oodpfa` defaults to False until armed or enabled by owner)."""
    s = _store(hub_or_store)
    pol = _policy_map(s).get(project) or {}
    return {
        "project": project,
        "require_oodpfa": bool(pol.get("require_oodpfa", False)),
    }


def set_project_policy(hub_or_store, project, *, require_oodpfa, actor="owner"):
    """Owner-only: enable or disable persistent strict OODPFA launch gating on a project."""
    if actor != "owner":
        raise PermissionError("only the owner may change project OODPFA policy")
    if not project:
        raise ValueError("project is required")
    s = _store(hub_or_store)
    with _LOCK:
        cur = _policy_map(s)
        cur[project] = {"require_oodpfa": bool(require_oodpfa), "updated_at": now()}
        s.set_setting(SETTING_POLICY, cur)
    s.event("owner", "system", f"oodpfa policy for {project}: require_oodpfa={bool(require_oodpfa)}")
    return project_policy(s, project)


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
        "evidence": oofda._jload(row["evidence_json"], {}),
        "prev_hash": row["prev_hash"],
        "receipt_hash": row["receipt_hash"],
        "created_at": row["created_at"],
    }


def _cycle_view(s, row, *, include_receipts=False):
    if not row:
        return None
    state = row["state"]
    phase = row["phase"]
    plan_ok = bool(row["plan_ok"])
    falsify_ok = bool(row["falsify_ok"])
    next_req = NEXT_PHASE.get(phase) if state == ACTIVE_STATE else None
    launch_blocked = bool(state == ACTIVE_STATE and (phase != "ACT" or not plan_ok or not falsify_ok))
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
        "plan_ok": plan_ok,
        "plan_receipt_id": row["plan_receipt_id"] or None,
        "falsify_ok": falsify_ok,
        "falsify_verdict": row["falsify_verdict"] or None,
        "falsify_receipt_id": row["falsify_receipt_id"] or None,
        "monkey_bound_capped": bool(row["monkey_bound_capped"]),
        "residual_check_surface": oofda._jload(row["residual_surface_json"], []),
        "snapshot": oofda._jload(row["snapshot_json"], {}),
        "launch_blocked": launch_blocked,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "closed_at": row["closed_at"],
    }
    if include_receipts:
        rrows = s.q("SELECT * FROM oodpfa_receipts WHERE cycle_id=? ORDER BY seq ASC", (row["id"],))
        out["receipts"] = [_receipt_view(r) for r in rrows]
    return out


def _mirror_ledger(project, actor, phase, cycle_id, receipt_id, receipt_hash, summary, evidence, verdict=""):
    """Best-effort mirror of committed OODPFA receipts into Switchboard's Verified Ledger."""
    try:
        kind = "verdict" if phase in ("FALSIFY", "DONE", "ABORTED", "CAPPED", "OVERRIDDEN") else "checkpoint"
        vstate = "verified" if phase in ("PLAN", "FALSIFY", "ACT", "DONE", "ABORTED", "CAPPED", "OVERRIDDEN") else "confirmed"
        vledger.append_entry(
            scope=f"oodpfa_{project}",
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
            summary=f"OODPFA {cycle_id} {phase} ({receipt_id}): {summary[:180]}",
        )
    except Exception:
        pass


def _verify_plan_evidence(evidence):
    """Fail-closed verifier for the mandatory PLAN phase (requires concrete kill-gates or host-verified plan file)."""
    if not isinstance(evidence, dict):
        raise PermissionError(
            "PLAN refused (fail-closed): provide at least one concrete --kill-gate criterion "
            "or a host-verified non-empty --plan-file PATH[:SHA256]"
        )

    verified = {}
    plan_checks = 0

    # 1. Explicit falsifiable kill-gates (concrete abort/stop conditions before ACT).
    kill_gates = []
    for raw in oofda._as_list(evidence.get("kill_gates")) + oofda._as_list(evidence.get("kill_gate")):
        item = str(raw or "").strip()
        if item:
            kill_gates.append(item[:500])
    if kill_gates:
        verified["kill_gates"] = kill_gates[:20]
        plan_checks += len(verified["kill_gates"])

    # 2. Host-verified pinned plan file(s) on disk (must exist, non-empty, optional sha256 prefix pin verified).
    pfiles = oofda._as_list(evidence.get("plan_files")) + oofda._as_list(evidence.get("plan_file"))
    if pfiles:
        pf_out = []
        for item in pfiles:
            if isinstance(item, dict):
                raw_p = str(item.get("path") or "").strip()
                exp_sha = str(item.get("sha256") or "").strip().lower()
            else:
                raw_p = str(item or "").strip()
                exp_sha = ""
            if not raw_p:
                raise PermissionError("plan file entry is missing path")
            p = os.path.abspath(os.path.expanduser(raw_p))
            if not os.path.isfile(p):
                raise PermissionError(f"plan file not found: {raw_p!r}")
            sha, size = oofda._sha256_file(p)
            if size <= 0:
                raise PermissionError(f"plan file is empty: {p}")
            if exp_sha:
                if not oofda.HEX_SHA_RX.match(exp_sha):
                    raise PermissionError(f"invalid expected sha256 pin for plan file {p}: {exp_sha!r}")
                if not sha.startswith(exp_sha):
                    raise PermissionError(
                        f"plan file sha256 mismatch for {p}: expected {exp_sha}, got {sha[:len(exp_sha)]}"
                    )
            pf_out.append({"path": p, "bytes": size, "sha256": sha})
            plan_checks += 1
        verified["plan_files"] = pf_out

    # Optional structured execution steps (recorded alongside kill-gates or pinned plan file).
    steps = []
    for raw in oofda._as_list(evidence.get("steps")) + oofda._as_list(evidence.get("step")):
        st = str(raw or "").strip()
        if st:
            steps.append(st[:400])
    if steps:
        verified["steps"] = steps[:30]

    if plan_checks < 1:
        raise PermissionError(
            "PLAN refused (fail-closed): summary alone is insufficient; provide at least one concrete "
            "--kill-gate criterion or a host-verified --plan-file PATH[:SHA256]"
        )
    verified["plan_checks_passed"] = plan_checks
    return verified


def render_trigger_block(cycle):
    """Render deterministic `[SB-OODPFA-TRIGGERED]` context block injected when Owner invokes OODPFA."""
    cid = cycle["id"]
    proj = cycle["project"]
    snap = cycle.get("snapshot") or {}
    live_n = int(snap.get("live_jobs_count") or 0)
    qcounts = snap.get("queue_counts") or {}
    qstr = ", ".join(f"{k}={v}" for k, v in sorted(qcounts.items())) if qcounts else "empty"
    return (
        f"{MARKER} Deterministic OODPFA 6-phase gate ARMED on project `{proj}` "
        f"(cycle `{cid}`, receipt `{cycle['last_receipt_id']}`, phase=`{cycle['phase']}`, next=`{cycle['next_phase']}`).\n"
        f"- Gate rule: **Observe -> Orient -> Decide -> Plan -> Falsify -> Act** "
        f"(mandatory concrete `PLAN` after `DECIDE`, mandatory mechanical S=0 `FALSIFY` strictly after `PLAN` and strictly before `ACT`).\n"
        f"- Live jobs preserved untouched (`{live_n}` active); queue snapshot: `{qstr}`. New impulsive `sb run` / `sb queue add|start|resume` / `sb spawn` launches on `{proj}` are deterministically BLOCKED (409) until `PLAN` and `FALSIFY(SURVIVED)` complete and `ACT` is entered.\n"
        f"- Required monotonic steps:\n"
        f"  1. `sb oodpfa observe {cid} --summary '<verified on-disk/queue/job state>'`\n"
        f"  2. `sb oodpfa orient {cid} --summary '<framing / structure / constraints>'`\n"
        f"  3. `sb oodpfa decide {cid} --summary '<chosen direction / bounded decision>'`\n"
        f"  4. `sb oodpfa plan {cid} --summary '<concrete plan>' (--kill-gate '<abort criterion>' | --plan-file PATH[:SHA256])`\n"
        f"  5. `sb oodpfa falsify {cid} --verdict survived|falsified|monkey_bound_cap --summary '<S=0 test of plan>' (--attest att-... | --nogood-check PATH | --file PATH | --stopcap-receipt PATH)`\n"
        f"  6. `sb oodpfa act {cid} --summary '<bounded action scope>'` (then `sb oodpfa done {cid}` when complete)."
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
    """Deterministically arm an OODPFA cycle on `project` (idempotent on `(project, prompt_hash)`)."""
    if not project:
        raise ValueError("project is required")
    s = _store(hub_or_store)
    _ensure_tables(s)
    clean_text = (text or "").strip()[:1000]
    ph = (prompt_hash or "").strip()[:64] or (prompt_digest(clean_text) if clean_text else "")

    with _LOCK:
        if ph:
            existing = s.one(
                "SELECT * FROM oodpfa_cycles WHERE project=? AND prompt_hash=? ORDER BY created_at DESC LIMIT 1",
                (project, ph),
            )
            if existing:
                view = _cycle_view(s, existing, include_receipts=True)
                return {"cycle": view, "duplicate": True, "injection_text": render_trigger_block(view)}

        if not force_new:
            cur_open = s.one(
                "SELECT * FROM oodpfa_cycles WHERE project=? AND state='ACTIVE' AND phase='TRIGGERED' "
                "ORDER BY created_at DESC LIMIT 1",
                (project,),
            )
            if cur_open:
                view = _cycle_view(s, cur_open, include_receipts=True)
                return {"cycle": view, "duplicate": False, "reused_armed": True, "injection_text": render_trigger_block(view)}

        ts = now()
        cid = new_id("oodpfa")
        rid = _new_receipt_id()
        snap = oofda._project_snapshot(s, project)
        summary = f"OODPFA triggered ({source}) by {triggered_by}" + (f": {clean_text[:160]}" if clean_text else "")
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
                "INSERT INTO oodpfa_cycles("
                "id, project, agent, triggered_by, trigger_source, trigger_text, prompt_hash, "
                "state, phase, seq, last_receipt_id, last_hash, plan_ok, plan_receipt_id, "
                "falsify_ok, falsify_verdict, falsify_receipt_id, monkey_bound_capped, "
                "residual_surface_json, snapshot_json, created_at, updated_at, closed_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid, project, agent or "", triggered_by or "owner", source or "api", clean_text, ph,
                    ACTIVE_STATE, "TRIGGERED", 1, rid, rhash, 0, "",
                    0, "", "", 0, "[]", json.dumps(snap), ts, ts, None,
                ),
            )
            s.x(
                "INSERT INTO oodpfa_receipts("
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
        s.event(agent or "owner", "system", f"OODPFA triggered on {project}: {cid} ({rid}, source={source})")
        _mirror_ledger(project, triggered_by or "owner", "TRIGGERED", cid, rid, rhash, summary, ev)
        row = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (cid,))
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
    """Advance an OODPFA cycle strictly one phase forward along TRIGGERED -> OBSERVE -> ORIENT -> DECIDE -> PLAN -> FALSIFY -> ACT -> DONE."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    target = str(phase or "").strip().upper()
    if target not in ("OBSERVE", "ORIENT", "DECIDE", "PLAN", "FALSIFY", "ACT", "DONE"):
        raise ValueError(
            f"unsupported OODPFA phase {phase!r}; expected OBSERVE, ORIENT, DECIDE, PLAN, FALSIFY, ACT, or DONE"
        )
    clean_summary = (summary or "").strip()
    if not clean_summary:
        raise ValueError(f"OODPFA phase {target} requires a non-empty summary")
    if len(clean_summary) > 4000:
        clean_summary = clean_summary[:3997] + "..."

    with _LOCK:
        row = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (cycle_id,))
        if not row:
            raise LookupError(f"OODPFA cycle not found: {cycle_id}")
        proj = row["project"]
        if project_scope and project_scope != proj:
            raise PermissionError(f"OODPFA cycle {cycle_id} belongs to project {proj!r}, not {project_scope!r}")
        if row["state"] != ACTIVE_STATE:
            raise PermissionError(
                f"OODPFA cycle {cycle_id} is closed (state={row['state']}, phase={row['phase']}); "
                "start a new OODPFA cycle for new work"
            )

        cur_phase = row["phase"]
        expected = NEXT_PHASE.get(cur_phase)
        if target != expected:
            if target == "FALSIFY" and not int(row["plan_ok"] or 0):
                raise PermissionError(
                    f"OODPFA invariant violation on {cycle_id}: cannot enter FALSIFY from {cur_phase} "
                    f"before mandatory DECIDE -> PLAN completes (next required phase: {expected})"
                )
            if target == "ACT" and (not int(row["plan_ok"] or 0) or not int(row["falsify_ok"] or 0)):
                raise PermissionError(
                    f"OODPFA invariant violation on {cycle_id}: cannot enter ACT from {cur_phase} "
                    f"before DECIDE -> PLAN -> FALSIFY(SURVIVED) completes (next required phase: {expected})"
                )
            raise PermissionError(
                f"OODPFA monotonic order violation on {cycle_id}: current phase is {cur_phase}, "
                f"expected next phase {expected} (got {target})"
            )

        new_state = ACTIVE_STATE
        plan_ok = int(row["plan_ok"] or 0)
        plan_rid = row["plan_receipt_id"] or ""
        falsify_ok = int(row["falsify_ok"] or 0)
        falsify_verdict = row["falsify_verdict"] or ""
        falsify_rid = row["falsify_receipt_id"] or ""
        capped_flag = int(row["monkey_bound_capped"] or 0)
        residual_surface = oofda._jload(row["residual_surface_json"], [])
        clean_verdict = ""
        ev_recorded = {}

        if target == "OBSERVE":
            snap = oofda._project_snapshot(s, proj)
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
        elif target == "DECIDE":
            ev_recorded = {}
            if isinstance(evidence, dict):
                if evidence.get("decision_scope"):
                    ev_recorded["decision_scope"] = str(evidence["decision_scope"])[:1000]
                if evidence.get("alternatives"):
                    ev_recorded["alternatives"] = [str(x)[:300] for x in oofda._as_list(evidence["alternatives"]) if str(x).strip()][:10]
        elif target == "PLAN":
            verified_plan = _verify_plan_evidence(evidence or {})
            ev_recorded = verified_plan
            plan_ok = 1
        elif target == "FALSIFY":
            if not plan_ok or not plan_rid:
                raise PermissionError(
                    f"OODPFA invariant violation on {cycle_id}: FALSIFY requires completed PLAN receipt first"
                )
            clean_verdict = str(verdict or "").strip().upper()
            if clean_verdict not in FALSIFY_VERDICTS:
                raise ValueError(
                    f"OODPFA FALSIFY requires --verdict in {sorted(FALSIFY_VERDICTS)} (got {verdict!r})"
                )
            verified = oofda._verify_falsify_evidence(s, proj, evidence or {})
            verified["plan_receipt_id"] = plan_rid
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
        elif target == "ACT":
            if not plan_ok or not falsify_ok or falsify_verdict != "SURVIVED":
                raise PermissionError(
                    f"OODPFA invariant violation: ACT requires verified PLAN + FALSIFY verdict=SURVIVED "
                    f"(plan_ok={bool(plan_ok)}, verdict={falsify_verdict!r})"
                )
            ev_recorded = {"plan_receipt_id": plan_rid, "falsify_receipt_id": falsify_rid}
            if close:
                new_state = "DONE"
        elif target == "DONE":
            if not plan_ok or not falsify_ok or falsify_verdict != "SURVIVED":
                raise PermissionError("OODPFA DONE requires completed DECIDE -> PLAN -> FALSIFY(SURVIVED) -> ACT")
            ev_recorded = {"plan_receipt_id": plan_rid, "falsify_receipt_id": falsify_rid}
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
        if target == "PLAN":
            plan_rid = rid
        elif target == "FALSIFY":
            falsify_rid = rid
        closed_at = ts if new_state != ACTIVE_STATE else None

        with s.tx():
            s.x(
                "INSERT INTO oodpfa_receipts("
                "id, cycle_id, project, seq, phase, actor, verdict, summary, evidence_json, prev_hash, receipt_hash, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid, cycle_id, proj, nxt_seq, target, actor or "owner", clean_verdict,
                    clean_summary, json.dumps(ev_recorded), prev_hash, rhash, ts,
                ),
            )
            s.x(
                "UPDATE oodpfa_cycles SET state=?, phase=?, seq=?, last_receipt_id=?, last_hash=?, "
                "plan_ok=?, plan_receipt_id=?, falsify_ok=?, falsify_verdict=?, falsify_receipt_id=?, "
                "monkey_bound_capped=?, residual_surface_json=?, updated_at=?, closed_at=? WHERE id=?",
                (
                    new_state, target, nxt_seq, rid, rhash,
                    plan_ok, plan_rid, falsify_ok, falsify_verdict, falsify_rid,
                    capped_flag, json.dumps(residual_surface), ts, closed_at, cycle_id,
                ),
            )

        s.event(
            actor or "owner",
            "system",
            f"OODPFA {cycle_id} -> {target}"
            + (f" ({clean_verdict})" if clean_verdict else "")
            + f" [state={new_state}, receipt={rid}]",
        )
        _mirror_ledger(proj, actor or "owner", target, cycle_id, rid, rhash, clean_summary, ev_recorded, clean_verdict)
        updated = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (cycle_id,))
        rrow = s.one("SELECT * FROM oodpfa_receipts WHERE id=?", (rid,))
        return {"cycle": _cycle_view(s, updated, include_receipts=True), "receipt": _receipt_view(rrow)}


def override_cycle(hub_or_store, cycle_id, reason, *, actor="owner"):
    """Owner-only break-glass: close/release an active OODPFA cycle with an immutable audit receipt."""
    if actor != "owner":
        raise PermissionError("only the owner may override/cancel an active OODPFA gate")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("override reason is required")
    s = _store(hub_or_store)
    _ensure_tables(s)
    with _LOCK:
        row = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (cycle_id,))
        if not row:
            raise LookupError(f"OODPFA cycle not found: {cycle_id}")
        if row["state"] != ACTIVE_STATE:
            raise PermissionError(f"OODPFA cycle {cycle_id} is already closed (state={row['state']})")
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
                "INSERT INTO oodpfa_receipts("
                "id, cycle_id, project, seq, phase, actor, verdict, summary, evidence_json, prev_hash, receipt_hash, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid, cycle_id, row["project"], nxt_seq, "OVERRIDDEN", "owner", "OWNER_OVERRIDE",
                    rec["summary"], json.dumps(ev), prev_hash, rhash, ts,
                ),
            )
            s.x(
                "UPDATE oodpfa_cycles SET state='OVERRIDDEN', seq=?, last_receipt_id=?, last_hash=?, "
                "updated_at=?, closed_at=? WHERE id=?",
                (nxt_seq, rid, rhash, ts, ts, cycle_id),
            )
        s.event("owner", "system", f"OODPFA {cycle_id} overridden by owner ({rid}): {clean_reason[:160]}")
        _mirror_ledger(row["project"], "owner", "OVERRIDDEN", cycle_id, rid, rhash, rec["summary"], ev, "OWNER_OVERRIDE")
        updated = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (cycle_id,))
        rrow = s.one("SELECT * FROM oodpfa_receipts WHERE id=?", (rid,))
        return {"cycle": _cycle_view(s, updated, include_receipts=True), "receipt": _receipt_view(rrow)}


def active_cycles(hub_or_store, project):
    """Return all ACTIVE OODPFA cycles for `project` (newest first)."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    rows = s.q(
        "SELECT * FROM oodpfa_cycles WHERE project=? AND state='ACTIVE' ORDER BY created_at DESC",
        (project,),
    )
    return [_cycle_view(s, r, include_receipts=False) for r in rows]


def check_launch_gate(hub_or_store, project, *, action="launch", actor="owner"):
    """Fail-closed launch gate enforced on new `sb run`, `sb chain add`, `sb queue add|start|resume`, `sb spawn`, etc.

    Never interrupts or kills already-running jobs. Blocks new impulsive launches whenever:
    - An ACTIVE OODPFA cycle exists on `project` whose phase != 'ACT' or `plan_ok != 1` or `falsify_ok != 1`, OR
    - `project_policy(project)['require_oodpfa']` is True and no ACTIVE cycle is in phase 'ACT' with `plan_ok == 1`
      and `falsify_ok == 1`.
    """
    if not project:
        return {"allowed": True, "cycle_id": None, "plan_receipt_id": None, "falsify_receipt_id": None}
    s = _store(hub_or_store)
    _ensure_tables(s)
    rows = s.q(
        "SELECT * FROM oodpfa_cycles WHERE project=? AND state='ACTIVE' ORDER BY created_at DESC",
        (project,),
    )
    blocking = [
        r for r in rows
        if r["phase"] != "ACT" or not int(r["plan_ok"] or 0) or not int(r["falsify_ok"] or 0)
    ]
    if blocking:
        b = blocking[0]
        nxt = NEXT_PHASE.get(b["phase"], "OBSERVE")
        raise PermissionError(
            f"OODPFA gate active on project {project!r} (cycle {b['id']}, phase={b['phase']}, next={nxt}): "
            f"{action} blocked until Observe -> Orient -> Decide -> Plan (kill-gates/plan-file) -> "
            "Falsify (verified S=0 evidence) -> Act completes. Existing live jobs are untouched."
        )
    ready = [
        r for r in rows
        if r["phase"] == "ACT" and int(r["plan_ok"] or 0) == 1 and int(r["falsify_ok"] or 0) == 1
    ]
    if ready:
        return {
            "allowed": True,
            "cycle_id": ready[0]["id"],
            "plan_receipt_id": ready[0]["plan_receipt_id"] or None,
            "falsify_receipt_id": ready[0]["falsify_receipt_id"] or None,
        }
    pol = project_policy(s, project)
    if pol["require_oodpfa"]:
        raise PermissionError(
            f"OODPFA strict mode active on project {project!r}: {action} requires an active OODPFA cycle "
            "completed through Observe -> Orient -> Decide -> Plan -> Falsify (verified S=0) -> Act (`sb oodpfa trigger`)."
        )
    return {"allowed": True, "cycle_id": None, "plan_receipt_id": None, "falsify_receipt_id": None}


def verify_cycle(hub_or_store, cycle_id):
    """Independently verify an OODPFA cycle's full SHA-256 hash chain, monotonic 6-phase order, and PLAN/FALSIFY proofs."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    row = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (cycle_id,))
    if not row:
        raise LookupError(f"OODPFA cycle not found: {cycle_id}")
    rrows = s.q("SELECT * FROM oodpfa_receipts WHERE cycle_id=? ORDER BY seq ASC", (cycle_id,))
    errors = []
    prev_h = GENESIS_HASH
    prev_phase = None
    saw_plan_ok = False
    saw_falsify_survived = False
    for idx, r in enumerate(rrows, 1):
        if int(r["seq"]) != idx:
            errors.append(f"seq gap at index {idx}: got {r['seq']}")
        if r["prev_hash"] != prev_h:
            errors.append(f"prev_hash mismatch at seq {idx} ({r['id']})")
        ev = oofda._jload(r["evidence_json"], {})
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
            if ph == "PLAN":
                if not int(ev.get("plan_checks_passed") or 0):
                    errors.append(f"PLAN receipt {r['id']} lacks concrete kill-gates or pinned plan file")
                else:
                    saw_plan_ok = True
            if ph == "FALSIFY":
                if not saw_plan_ok:
                    errors.append(f"FALSIFY reached at seq {idx} before verified PLAN")
                if (r["verdict"] or "") == "SURVIVED":
                    if not int(ev.get("checks_passed") or 0):
                        errors.append(f"FALSIFY receipt {r['id']} lacks verified mechanical checks")
                    else:
                        saw_falsify_survived = True
            if ph in ("ACT", "DONE") and (not saw_plan_ok or not saw_falsify_survived):
                errors.append(f"phase {ph} reached at seq {idx} without verified PLAN and FALSIFY(SURVIVED)")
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
        "plan_ok": bool(row["plan_ok"]),
        "falsify_ok": bool(row["falsify_ok"]),
        "errors": errors,
    }


def get_cycle(hub_or_store, cycle_id):
    """Return full cycle view including ordered receipts and live chain verification."""
    s = _store(hub_or_store)
    _ensure_tables(s)
    row = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (cycle_id,))
    if not row:
        raise LookupError(f"OODPFA cycle not found: {cycle_id}")
    return {
        "cycle": _cycle_view(s, row, include_receipts=True),
        "verification": verify_cycle(s, cycle_id),
    }


def list_cycles(hub_or_store, project=None, *, include_all=False, limit=30):
    """List OODPFA cycles and launch-gate status (optionally filtered to one project)."""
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
    rows = s.q(f"SELECT * FROM oodpfa_cycles {where} ORDER BY updated_at DESC LIMIT ?", (*params, lim))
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
    """Hub-verified OODPFA receipt & Monkey-Bound cap metadata for Cross-Project Airlock (zero prose trust)."""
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
        r = s.one("SELECT * FROM oodpfa_receipts WHERE id=?", (rid,))
        if r and (not src_project or r["project"] == src_project):
            v = verify_cycle(s, r["cycle_id"])
            if v["valid"]:
                cyc = s.one("SELECT * FROM oodpfa_cycles WHERE id=?", (r["cycle_id"],))
                out["verified_receipt"] = {
                    "id": rid,
                    "cycle_id": r["cycle_id"],
                    "phase": r["phase"],
                    "verdict": r["verdict"] or None,
                    "plan_ok": bool(cyc["plan_ok"]) if cyc else False,
                    "falsify_ok": bool(cyc["falsify_ok"]) if cyc else False,
                }
                if cyc and int(cyc["monkey_bound_capped"] or 0):
                    out["monkey_bound_capped"] = True
                    out["residual_check_surface"] = oofda._jload(cyc["residual_surface_json"], [])
                break
        out["unverified_refs"].append(rid)

    if src_project and not out["monkey_bound_capped"]:
        for cid in dict.fromkeys(CYCLE_ID_RX.findall(body or "")):
            cyc = s.one("SELECT * FROM oodpfa_cycles WHERE id=? AND project=?", (cid, src_project))
            if cyc and int(cyc["monkey_bound_capped"] or 0):
                v = verify_cycle(s, cid)
                if v["valid"]:
                    out["monkey_bound_capped"] = True
                    out["residual_check_surface"] = oofda._jload(cyc["residual_surface_json"], [])
                    if not out["verified_receipt"]:
                        out["verified_receipt"] = {
                            "id": cyc["last_receipt_id"],
                            "cycle_id": cid,
                            "phase": cyc["phase"],
                            "verdict": cyc["falsify_verdict"] or None,
                            "plan_ok": bool(cyc["plan_ok"]),
                            "falsify_ok": bool(cyc["falsify_ok"]),
                        }
                    break
    return out


def capture_oodpfa_from_transcript(hub_or_store, project, path, provider, *, agent_id="", limit=6):
    """Auto-capture owner `OODPFA` triggers typed directly into terminals without hooks (idempotent)."""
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
            if not matches_oodpfa_trigger(body):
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
