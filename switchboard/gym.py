"""First-class Monkey Gym & Cantorian primitives: versioned project-scoped records, immutable revisions,
monotonic event cursor, typed forward/reverse links, and idempotent expected-rev commands.

Shared contract across all 8 first-class kinds:
  - cantorian  : versioned partition of possible cases preserving both poles on tie, cells, boundaries,
                 unresolved gaps (unknown/outside), separating evidence, and explicit falsifiers.
  - question   : alternatives, stake, unknown, cheapest witness, owner, next review, dispositions
                 including "revise_question" and "no_change".
  - gym_trial  : versioned environment, reset/transition rules, obs boundary, controls, metric/seed/limits,
                 replayable timeline separating `known_then` from `hindsight`.
  - checkpoint : immutable state + manifest, parent, event cursor, fork/restore/diverge/handoff,
                 fail-closed merge requiring explicit `suffix_equiv_proof`.
  - witness    : predicted obs, cost (raw/overhead/paid/unknown), deadline, null_control, source_lineage,
                 shared `evidence_root` (copies never double-counted as independent), and explicit
                 `obs_status` in {observed, measured_zero, silence, invalid, missing}.
  - constraint : scope, failure predicate, smallest reproducer, exception, reopen condition, retest price;
                 strictly separates `past_failure` from `proved_exclusion` (verified bound + scope required).
  - budget     : reserve/settle/missed_charged across time/compute/storage/attention decoupled from permissions.
  - review     : advisory -> review/defer -> disposition with evidence & revisit criteria; ranking never activates.
"""
import hashlib
import json
import uuid
from datetime import datetime, timezone

SCHEMA_VERSION = "sb_gym_v1"

KINDS = {
    "cantorian": "cant",
    "question": "qst",
    "gym_trial": "trl",
    "checkpoint": "chk",
    "witness": "wit",
    "constraint": "cst",
    "budget": "bdg",
    "review": "rev",
}

WITNESS_STATUSES = frozenset({"observed", "measured_zero", "silence", "invalid", "missing"})
QUESTION_DISPOSITIONS = frozenset({"open", "decide", "revise_question", "no_change", "deferred"})
CONSTRAINT_KINDS = frozenset({"past_failure", "proved_exclusion"})
BUDGET_RESOURCES = frozenset({"time", "compute", "storage", "attention"})
REVIEW_DISPOSITIONS = frozenset({"open", "accept_for_review", "defer", "decide", "stale"})
CANTORIAN_OPS = frozenset({"split", "compare", "replay", "defer", "reopen", "supersede", "exclude", "update"})
CHECKPOINT_OPS = frozenset({"fork", "restore", "diverge", "handoff", "merge", "update", "defer", "reopen", "supersede"})
GENERIC_OPS = frozenset({"update", "defer", "reopen", "supersede"})


class RevisionConflictError(PermissionError):
    """Raised when `expected_rev` does not match the record's current immutable revision (HTTP 409)."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_rec_id(kind: str) -> str:
    prefix = KINDS[kind]
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _belnap_from_flags(has_support: bool, has_refutation: bool, explicit: str | None = None) -> str:
    if explicit and explicit.upper() in ("T", "F", "B", "U") and not (has_support or has_refutation):
        return explicit.upper()
    if has_support and has_refutation:
        return "B"
    if has_support:
        return "T"
    if has_refutation:
        return "F"
    return "U"


def _norm_cost(raw_cost) -> dict:
    c = raw_cost if isinstance(raw_cost, dict) else {}
    return {
        "raw": c.get("raw"),
        "overhead": c.get("overhead"),
        "paid": c.get("paid"),
        "unknown": c.get("unknown"),
    }


def _validate_and_normalize(kind: str, title: str, payload: dict, *, rec_id: str) -> tuple[dict, str, str]:
    """Validate kind-specific invariants fail-closed and return (normalized_payload, belnap, status)."""
    if kind not in KINDS:
        raise ValueError(f"unknown gym primitive kind: {kind!r}; expected one of {sorted(KINDS)}")
    p = dict(payload) if isinstance(payload, dict) else {}
    has_sup = bool(p.get("has_support"))
    has_ref = bool(p.get("has_refutation"))
    belnap = _belnap_from_flags(has_sup, has_ref, p.get("belnap"))
    status = str(p.get("status") or "open")

    if kind == "cantorian":
        p.setdefault("question", title)
        p.setdefault("scope", "")
        p.setdefault("units", "")
        p.setdefault("horizon", "")
        p.setdefault("start_state_ref", "")
        p.setdefault("coordinates", {})
        p.setdefault("cells", [])
        p.setdefault("boundaries", [])
        p.setdefault("unknown_outside", "")
        pairs = p.get("pairs")
        if pairs is None:
            pairs = []
        if not isinstance(pairs, list):
            raise ValueError("cantorian.pairs must be a list")
        norm_pairs = []
        for idx, pr in enumerate(pairs):
            if not isinstance(pr, dict):
                raise ValueError("each cantorian pair must be an object")
            if not pr.get("left_ref") or not pr.get("right_ref"):
                raise ValueError("cantorian pair must keep both left_ref and right_ref poles")
            norm_pairs.append({
                "pair_id": str(pr.get("pair_id") or f"pair-{idx + 1}"),
                "left_ref": str(pr["left_ref"]),
                "right_ref": str(pr["right_ref"]),
                "held_fixed": pr.get("held_fixed", ""),
                "change_set": pr.get("change_set", ""),
                "distance_rule": pr.get("distance_rule", ""),
                "tolerance": pr.get("tolerance"),
                "predicted_distinction": pr.get("predicted_distinction", ""),
                "falsifier_ref": pr.get("falsifier_ref", ""),
                "witness_refs": list(pr.get("witness_refs") or []),
                "cost": _norm_cost(pr.get("cost")),
                "outcome": str(pr.get("outcome") or "unresolved"),
            })
        p["pairs"] = norm_pairs
        p["has_support"] = has_sup
        p["has_refutation"] = has_ref

    elif kind == "question":
        disp = str(p.get("disposition") or "open")
        if disp not in QUESTION_DISPOSITIONS:
            raise ValueError(f"invalid question disposition {disp!r}; expected one of {sorted(QUESTION_DISPOSITIONS)}")
        p["disposition"] = disp
        p.setdefault("alternatives", [])
        p.setdefault("stake", "")
        p.setdefault("unknown", "")
        p.setdefault("cheapest_witness", "")
        p.setdefault("owner", "")
        p.setdefault("next_review", "")
        status = disp

    elif kind == "gym_trial":
        p.setdefault("gym_id", "")
        p.setdefault("gym_version", "1")
        p.setdefault("env_spec", {})
        p.setdefault("reset_rules", "")
        p.setdefault("transition_rules", "")
        p.setdefault("obs_boundary", "")
        p.setdefault("controls", {})
        p.setdefault("metric", "")
        p.setdefault("direction", "min")
        p.setdefault("unit", "")
        p.setdefault("seed", None)
        p.setdefault("limits", {})
        p.setdefault("known_then", {})
        p.setdefault("hindsight", {})
        p.setdefault("timeline", [])
        p.setdefault("job_id", "")

    elif kind == "checkpoint":
        p.setdefault("parent_id", "")
        p.setdefault("branch_name", "main")
        p.setdefault("event_cursor", 0)
        p.setdefault("manifest", {})
        p.setdefault("suffix_equiv_proof", "")
        if status == "merged" and not str(p.get("suffix_equiv_proof") or "").strip():
            raise ValueError("checkpoint merge requires explicit non-empty suffix_equiv_proof")

    elif kind == "witness":
        obs_st = str(p.get("obs_status") or "missing").strip().lower()
        if obs_st not in WITNESS_STATUSES:
            raise ValueError(f"witness.obs_status must be one of {sorted(WITNESS_STATUSES)}, got {obs_st!r}")
        p["obs_status"] = obs_st
        p.setdefault("predicted_obs", "")
        p["cost"] = _norm_cost(p.get("cost"))
        p.setdefault("deadline", "")
        p.setdefault("null_control", "")
        p.setdefault("source_lineage", "")
        p.setdefault("observed_value", None)
        p.setdefault("attest_id", "")
        p.setdefault("receipt_path", "")
        p.setdefault("receipt_sha256", "")
        # Multiple copies/views of one observation share one evidence_root so independence never double-counts.
        ev_root = str(p.get("evidence_root") or "").strip()
        if not ev_root:
            ev_root = str(p.get("attest_id") or p.get("receipt_sha256") or rec_id).strip()
        p["evidence_root"] = ev_root
        status = obs_st

    elif kind == "constraint":
        ck = str(p.get("constraint_kind") or "past_failure").strip().lower()
        if ck not in CONSTRAINT_KINDS:
            raise ValueError(f"constraint_kind must be one of {sorted(CONSTRAINT_KINDS)}, got {ck!r}")
        if ck == "proved_exclusion":
            if not str(p.get("verified_bound") or "").strip() or not str(p.get("scope") or "").strip():
                raise ValueError("proved_exclusion requires both non-empty verified_bound and scope")
        p["constraint_kind"] = ck
        p.setdefault("scope", "")
        p.setdefault("failure_predicate", "")
        p.setdefault("smallest_reproducer", "")
        p.setdefault("exception_note", "")
        p.setdefault("reopen_condition", "")
        p.setdefault("retest_price", None)
        p.setdefault("verified_bound", "")

    elif kind == "budget":
        rk = str(p.get("resource_kind") or "compute").strip().lower()
        if rk not in BUDGET_RESOURCES:
            raise ValueError(f"budget.resource_kind must be one of {sorted(BUDGET_RESOURCES)}, got {rk!r}")
        p["resource_kind"] = rk
        p["reserved"] = float(p.get("reserved") or 0.0)
        p["settled"] = float(p.get("settled") or 0.0)
        p["missed_charged"] = float(p.get("missed_charged") or 0.0)
        p.setdefault("unit", "")
        p.setdefault("authority_ref", "")
        p["decoupled_from_permissions"] = True

    elif kind == "review":
        disp = str(p.get("disposition") or "open").strip().lower()
        if disp not in REVIEW_DISPOSITIONS:
            raise ValueError(f"review.disposition must be one of {sorted(REVIEW_DISPOSITIONS)}, got {disp!r}")
        p["disposition"] = disp
        p.setdefault("advisory_id", "")
        p.setdefault("evidence_refs", [])
        p.setdefault("revisit_criteria", "")
        p.setdefault("unresolved_alternatives", [])
        p.setdefault("decider", "")
        p["ranking_cannot_activate"] = True
        status = disp

    return p, belnap, status


def ensure_schema(store):
    """Create additive SQLite tables for first-class Monkey Gym & Cantorian primitives (idempotent)."""
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS gym_records (
            id TEXT PRIMARY KEY,
            project TEXT NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL,
            rev INTEGER NOT NULL DEFAULT 1,
            schema_version TEXT NOT NULL,
            belnap TEXT NOT NULL DEFAULT 'U',
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            updated_by TEXT NOT NULL,
            superseded_by TEXT
        );
        CREATE INDEX IF NOT EXISTS gym_records_proj_kind ON gym_records(project, kind, updated_at);

        CREATE TABLE IF NOT EXISTS gym_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id TEXT NOT NULL,
            project TEXT NOT NULL,
            kind TEXT NOT NULL,
            rev INTEGER NOT NULL,
            op TEXT NOT NULL,
            actor TEXT NOT NULL,
            cmd_id TEXT,
            payload_json TEXT NOT NULL,
            diff_summary TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS gym_revisions_rec ON gym_revisions(record_id, rev);

        CREATE TABLE IF NOT EXISTS gym_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            src_id TEXT NOT NULL,
            src_kind TEXT NOT NULL,
            rel TEXT NOT NULL,
            dst_id TEXT NOT NULL,
            dst_kind TEXT NOT NULL,
            meta_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL,
            UNIQUE(project, src_id, rel, dst_id)
        );
        CREATE INDEX IF NOT EXISTS gym_links_src ON gym_links(project, src_id);
        CREATE INDEX IF NOT EXISTS gym_links_dst ON gym_links(project, dst_id);

        CREATE TABLE IF NOT EXISTS gym_events (
            cursor INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            record_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            rev INTEGER NOT NULL,
            op TEXT NOT NULL,
            actor TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS gym_events_proj_cur ON gym_events(project, cursor);

        CREATE TABLE IF NOT EXISTS gym_cmds (
            project TEXT NOT NULL,
            cmd_id TEXT NOT NULL,
            record_id TEXT NOT NULL,
            rev INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(project, cmd_id)
        );
    """)


def _row_to_record(row) -> dict:
    return {
        "id": row["id"],
        "project": row["project"],
        "kind": row["kind"],
        "title": row["title"],
        "status": row["status"],
        "rev": int(row["rev"]),
        "schema_version": row["schema_version"],
        "belnap": row["belnap"],
        "payload": json.loads(row["payload_json"] or "{}"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_by": row["created_by"],
        "updated_by": row["updated_by"],
        "superseded_by": row["superseded_by"],
    }


def _latest_cursor(store, project: str) -> int:
    row = store.db.execute("SELECT MAX(cursor) AS c FROM gym_events WHERE project=?", (project,)).fetchone()
    return int(row["c"] or 0) if row else 0


def _append_event(store, project: str, record_id: str, kind: str, rev: int, op: str, actor: str, summary: str, ts: str) -> int:
    cur = store.db.execute(
        "INSERT INTO gym_events(project, record_id, kind, rev, op, actor, summary, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (project, record_id, kind, rev, op, actor, summary[:300], ts),
    )
    return int(cur.lastrowid)


def _check_idempotent(store, project: str, cmd_id: str | None) -> dict | None:
    if not cmd_id:
        return None
    row = store.db.execute(
        "SELECT response_json FROM gym_cmds WHERE project=? AND cmd_id=?",
        (project, cmd_id),
    ).fetchone()
    if not row:
        return None
    out = json.loads(row["response_json"])
    out["idempotent_replay"] = True
    return out


def _save_idempotent(store, project: str, cmd_id: str | None, record_id: str, rev: int, resp: dict, ts: str):
    if not cmd_id:
        return
    store.db.execute(
        "INSERT OR IGNORE INTO gym_cmds(project, cmd_id, record_id, rev, response_json, created_at) VALUES (?,?,?,?,?,?)",
        (project, cmd_id, record_id, rev, json.dumps(resp, sort_keys=True), ts),
    )


def create_record(
    store,
    project: str,
    *,
    kind: str,
    title: str,
    payload: dict | None = None,
    actor: str = "owner",
    cmd_id: str | None = None,
    record_id: str | None = None,
) -> dict:
    """Create a new first-class Monkey Gym or Cantorian record (rev=1) with append-only revision + event."""
    ensure_schema(store)
    prev = _check_idempotent(store, project, cmd_id)
    if prev is not None:
        return prev
    title = str(title or "").strip()
    if not title:
        raise ValueError("title is required")
    rec_id = str(record_id or "").strip() or _new_rec_id(kind)
    norm_payload, belnap, status = _validate_and_normalize(kind, title, payload or {}, rec_id=rec_id)
    ts = _utc_now()
    p_json = json.dumps(norm_payload, sort_keys=True)
    store.db.execute(
        """INSERT INTO gym_records(id, project, kind, title, status, rev, schema_version, belnap,
           payload_json, created_at, updated_at, created_by, updated_by, superseded_by)
           VALUES (?,?,?,?,?,1,?,?,?,?,?,?,?,NULL)""",
        (rec_id, project, kind, title, status, SCHEMA_VERSION, belnap, p_json, ts, ts, actor, actor),
    )
    store.db.execute(
        """INSERT INTO gym_revisions(record_id, project, kind, rev, op, actor, cmd_id, payload_json, diff_summary, created_at)
           VALUES (?,?,?,1,'create',?,?,?,?,?)""",
        (rec_id, project, kind, actor, cmd_id, p_json, f"created {kind}: {title[:120]}", ts),
    )
    cursor = _append_event(store, project, rec_id, kind, 1, "create", actor, f"created {kind} {rec_id}: {title}", ts)
    row = store.db.execute("SELECT * FROM gym_records WHERE id=?", (rec_id,)).fetchone()
    resp = {"ok": True, "record": _row_to_record(row), "cursor": cursor, "idempotent_replay": False}
    _save_idempotent(store, project, cmd_id, rec_id, 1, resp, ts)
    return resp


def apply_op(
    store,
    project: str,
    record_id: str,
    *,
    op: str,
    expected_rev: int,
    patch: dict | None = None,
    actor: str = "owner",
    cmd_id: str | None = None,
) -> dict:
    """Apply an audited, idempotent, expected_rev-checked operation on an existing record."""
    ensure_schema(store)
    prev = _check_idempotent(store, project, cmd_id)
    if prev is not None:
        return prev
    row = store.db.execute("SELECT * FROM gym_records WHERE project=? AND id=?", (project, record_id)).fetchone()
    if not row:
        raise LookupError(f"gym record {record_id} not found on project {project}")
    rec = _row_to_record(row)
    if int(expected_rev) != rec["rev"]:
        raise RevisionConflictError(
            f"revision conflict on {record_id}: expected_rev={expected_rev}, current_rev={rec['rev']}"
        )
    kind = rec["kind"]
    op = str(op or "").strip().lower()
    allowed = CANTORIAN_OPS if kind == "cantorian" else (CHECKPOINT_OPS if kind == "checkpoint" else GENERIC_OPS)
    if op not in allowed:
        raise ValueError(f"operation {op!r} not allowed for kind={kind!r}; expected one of {sorted(allowed)}")

    p = dict(rec["payload"])
    d = dict(patch) if isinstance(patch, dict) else {}
    title = str(d.pop("title", rec["title"]) or rec["title"]).strip()
    status = rec["status"]
    superseded_by = rec["superseded_by"]
    diff_bits = [op]

    if kind == "cantorian":
        if op == "split":
            cell = d.get("cell")
            if isinstance(cell, dict):
                cells = list(p.get("cells") or [])
                cells.append(cell)
                p["cells"] = cells
                diff_bits.append(f"added cell {cell.get('cell_id') or cell.get('label') or len(cells)}")
            if isinstance(d.get("boundary"), dict):
                bounds = list(p.get("boundaries") or [])
                bounds.append(d["boundary"])
                p["boundaries"] = bounds
        elif op == "compare":
            pair = d.get("pair")
            if isinstance(pair, dict):
                pairs = list(p.get("pairs") or [])
                pairs.append(pair)
                p["pairs"] = pairs
                diff_bits.append(f"pair {pair.get('left_ref')} vs {pair.get('right_ref')}")
            if "has_support" in d:
                p["has_support"] = bool(d["has_support"])
            if "has_refutation" in d:
                p["has_refutation"] = bool(d["has_refutation"])
        elif op == "replay":
            replays = list(p.get("replays") or [])
            replays.append({"at": _utc_now(), "actor": actor, **{k: v for k, v in d.items() if k != "status"}})
            p["replays"] = replays
            diff_bits.append(f"replay #{len(replays)}")
        elif op == "exclude":
            # Helper invariant: NO automatic pruning from proximity/silence/score; hard exclusion needs verified bound+scope.
            bound = str(d.get("verified_bound") or "").strip()
            scope = str(d.get("scope") or p.get("scope") or "").strip()
            if not bound or not scope:
                raise ValueError("cantorian hard exclusion requires explicit verified_bound and scope (no proximity/silence pruning)")
            excls = list(p.get("exclusions") or [])
            excls.append({"verified_bound": bound, "scope": scope, "reason": d.get("reason", ""), "at": _utc_now(), "actor": actor})
            p["exclusions"] = excls
            diff_bits.append(f"excluded under bound={bound[:40]}")
        elif op == "defer":
            status = "deferred"
        elif op == "reopen":
            status = "open"
        elif op == "supersede":
            status = "superseded"
            superseded_by = str(d.get("superseded_by") or "") or superseded_by
        else:
            p.update(d)

    elif kind == "checkpoint":
        if op == "merge":
            proof = str(d.get("suffix_equiv_proof") or p.get("suffix_equiv_proof") or "").strip()
            if not proof:
                raise ValueError("checkpoint merge refused fail-closed: non-empty suffix_equiv_proof required")
            p["suffix_equiv_proof"] = proof
            status = "merged"
            diff_bits.append("merged with suffix_equiv_proof")
        elif op in ("fork", "restore", "diverge", "handoff"):
            status = {"fork": "forked", "restore": "restored", "diverge": "diverged", "handoff": "handed_off"}[op]
            p.update(d)
        elif op == "defer":
            status = "deferred"
        elif op == "reopen":
            status = "open"
        elif op == "supersede":
            status = "superseded"
            superseded_by = str(d.get("superseded_by") or "") or superseded_by
        else:
            p.update(d)

    else:
        if op == "defer":
            status = "deferred"
        elif op == "reopen":
            status = "open"
        elif op == "supersede":
            status = "superseded"
            superseded_by = str(d.get("superseded_by") or "") or superseded_by
        p.update(d)

    if d.get("note"):
        notes = list(p.get("notes") or [])
        notes.append({"at": _utc_now(), "actor": actor, "op": op, "note": str(d["note"])})
        p["notes"] = notes
        diff_bits.append(str(d["note"])[:80])

    p["status"] = status
    norm_payload, belnap, norm_status = _validate_and_normalize(kind, title, p, rec_id=record_id)
    if op in ("defer", "reopen", "supersede") or (kind == "checkpoint" and op in ("fork", "restore", "diverge", "handoff", "merge")):
        final_status = status
    else:
        final_status = norm_status

    next_rev = rec["rev"] + 1
    ts = _utc_now()
    p_json = json.dumps(norm_payload, sort_keys=True)
    diff_summary = " · ".join(diff_bits)[:240]

    # Atomic CAS update on rev to prevent concurrent clobber
    cur = store.db.execute(
        """UPDATE gym_records
           SET title=?, status=?, rev=?, belnap=?, payload_json=?, updated_at=?, updated_by=?, superseded_by=?
           WHERE project=? AND id=? AND rev=?""",
        (title, final_status, next_rev, belnap, p_json, ts, actor, superseded_by, project, record_id, rec["rev"]),
    )
    if cur.rowcount != 1:
        raise RevisionConflictError(f"concurrent modification on {record_id}; retry with latest rev")

    store.db.execute(
        """INSERT INTO gym_revisions(record_id, project, kind, rev, op, actor, cmd_id, payload_json, diff_summary, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (record_id, project, kind, next_rev, op, actor, cmd_id, p_json, diff_summary, ts),
    )
    cursor = _append_event(store, project, record_id, kind, next_rev, op, actor, f"{record_id} {diff_summary}", ts)
    updated_row = store.db.execute("SELECT * FROM gym_records WHERE id=?", (record_id,)).fetchone()
    resp = {"ok": True, "record": _row_to_record(updated_row), "cursor": cursor, "idempotent_replay": False}
    _save_idempotent(store, project, cmd_id, record_id, next_rev, resp, ts)
    return resp


def add_link(
    store,
    project: str,
    *,
    src_id: str,
    src_kind: str,
    rel: str,
    dst_id: str,
    dst_kind: str,
    meta: dict | None = None,
    actor: str = "owner",
) -> dict:
    """Create an idempotent typed link between any two records (supports external League/job/attest IDs)."""
    ensure_schema(store)
    src_id, rel, dst_id = str(src_id or "").strip(), str(rel or "").strip(), str(dst_id or "").strip()
    if not src_id or not rel or not dst_id:
        raise ValueError("src_id, rel, and dst_id are required")
    ts = _utc_now()
    m_json = json.dumps(meta or {}, sort_keys=True)
    store.db.execute(
        """INSERT OR IGNORE INTO gym_links(project, src_id, src_kind, rel, dst_id, dst_kind, meta_json, created_at, created_by)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (project, src_id, str(src_kind or "ref"), rel, dst_id, str(dst_kind or "ref"), m_json, ts, actor),
    )
    cursor = _append_event(store, project, src_id, str(src_kind or "ref"), 0, "link", actor, f"{src_id} -[{rel}]-> {dst_id}", ts)
    return {
        "ok": True,
        "link": {
            "project": project, "src_id": src_id, "src_kind": str(src_kind or "ref"),
            "rel": rel, "dst_id": dst_id, "dst_kind": str(dst_kind or "ref"),
            "meta": meta or {}, "created_at": ts, "created_by": actor,
        },
        "cursor": cursor,
    }


def list_links(store, project: str, *, target_id: str | None = None) -> list[dict]:
    ensure_schema(store)
    if target_id:
        rows = store.db.execute(
            "SELECT * FROM gym_links WHERE project=? AND (src_id=? OR dst_id=?) ORDER BY id DESC",
            (project, target_id, target_id),
        ).fetchall()
    else:
        rows = store.db.execute("SELECT * FROM gym_links WHERE project=? ORDER BY id DESC LIMIT 500", (project,)).fetchall()
    return [
        {
            "id": r["id"], "project": r["project"], "src_id": r["src_id"], "src_kind": r["src_kind"],
            "rel": r["rel"], "dst_id": r["dst_id"], "dst_kind": r["dst_kind"],
            "meta": json.loads(r["meta_json"] or "{}"), "created_at": r["created_at"], "created_by": r["created_by"],
        }
        for r in rows
    ]


def list_records(store, project: str, *, kind: str | None = None, status: str | None = None, limit: int = 200) -> dict:
    ensure_schema(store)
    q = "SELECT * FROM gym_records WHERE project=?"
    args = [project]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    if status:
        q += " AND status=?"
        args.append(status)
    q += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    args.append(max(1, min(int(limit or 200), 1000)))
    rows = store.db.execute(q, args).fetchall()
    return {
        "project": project,
        "schema_version": SCHEMA_VERSION,
        "cursor": _latest_cursor(store, project),
        "records": [_row_to_record(r) for r in rows],
    }


def get_record(store, project: str, record_id: str) -> dict:
    ensure_schema(store)
    row = store.db.execute("SELECT * FROM gym_records WHERE project=? AND id=?", (project, record_id)).fetchone()
    if not row:
        raise LookupError(f"gym record {record_id} not found on project {project}")
    revs = store.db.execute(
        "SELECT rev, op, actor, cmd_id, diff_summary, created_at FROM gym_revisions WHERE project=? AND record_id=? ORDER BY rev DESC",
        (project, record_id),
    ).fetchall()
    return {
        "project": project,
        "schema_version": SCHEMA_VERSION,
        "cursor": _latest_cursor(store, project),
        "record": _row_to_record(row),
        "links": list_links(store, project, target_id=record_id),
        "revisions": [dict(r) for r in revs],
    }


def list_events(store, project: str, *, since_cursor: int = 0, limit: int = 200) -> dict:
    ensure_schema(store)
    rows = store.db.execute(
        "SELECT cursor, project, record_id, kind, rev, op, actor, summary, created_at FROM gym_events WHERE project=? AND cursor>? ORDER BY cursor ASC LIMIT ?",
        (project, int(since_cursor or 0), max(1, min(int(limit or 200), 1000))),
    ).fetchall()
    return {
        "project": project,
        "since_cursor": int(since_cursor or 0),
        "cursor": _latest_cursor(store, project),
        "events": [dict(r) for r in rows],
    }


def count_independent_witnesses(store, project: str, witness_ids: list[str]) -> dict:
    """Count distinct `evidence_root` identities across witnesses so copies never double-count as independent."""
    ensure_schema(store)
    roots = {}
    statuses = {}
    missing_ids = []
    for wid in witness_ids or []:
        row = store.db.execute(
            "SELECT * FROM gym_records WHERE project=? AND id=? AND kind='witness'",
            (project, wid),
        ).fetchone()
        if not row:
            missing_ids.append(wid)
            continue
        p = json.loads(row["payload_json"] or "{}")
        er = str(p.get("evidence_root") or wid)
        st = str(p.get("obs_status") or "missing")
        roots.setdefault(er, []).append(wid)
        statuses[st] = statuses.get(st, 0) + 1
    return {
        "project": project,
        "total_witnesses": sum(len(v) for v in roots.values()),
        "independent_roots": len(roots),
        "roots": roots,
        "status_counts": statuses,
        "missing_ids": missing_ids,
    }
