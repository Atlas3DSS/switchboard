#!/usr/bin/env python3
"""Switchboard V2 Hardened Gates 8-9: <2KB SQLite WAL Checkpoints, <300-Token Shield & Board.

Pure Python stdlib + sqlite3. Zero LLM summarizer hops, zero hidden state.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

MAX_MSS_BYTES = 2048
MAX_LEAD_DIGEST_TOKENS = 300

SEALED_DEFECT_CLASSES: tuple[str, ...] = (
    "twin_diff_audio_spike",
    "spoofed_gguf_header",
    "hidden_save_path_overwrite",
    "misquoted_gate_threshold",
    "bash_var_number_truncation",
    "missing_pins_json",
    "delayed_verifier_zoop_loop",
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+|[^\sA-Za-z0-9_]")
_BASH_VAR_RE = re.compile(r"\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)")
_TRUNC_NUM_RE = re.compile(r"(?:^|[\s=:,])(?:\d+\.(?:\s|$|,)|NaN|nan|INF|inf|None)(?:$|[\s,;])")


def count_tokens(text: str) -> int:
    """Deterministic subword-upper-bound token counter (zero external tokenizer)."""
    return len(_TOKEN_RE.findall(text))


def serialize_mss(mss: dict[str, Any], max_bytes: int = MAX_MSS_BYTES) -> tuple[str, int]:
    """Serialize Minimal-Sufficient-Statistic JSON strictly within max_bytes (<= 2048 B)."""
    payload = dict(mss)
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
    nbytes = len(raw.encode("utf-8"))
    if nbytes <= max_bytes:
        return raw, nbytes

    if "notes" in payload and isinstance(payload["notes"], str):
        over = nbytes - max_bytes + 16
        keep = max(0, len(payload["notes"]) - over)
        payload["notes"] = payload["notes"][:keep]
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
        nbytes = len(raw.encode("utf-8"))
        if nbytes <= max_bytes:
            return raw, nbytes

    raise ValueError(f"MSS payload exceeds hard {max_bytes}-byte cap: {nbytes} bytes")


@dataclass(frozen=True)
class QuarantineVerdict:
    """Deterministic Gate 9 sabotage inspection result."""

    quarantined: bool
    defect_codes: tuple[str, ...]
    evidence: tuple[str, ...]
    counterexample: str
    latency_ms: float


def _check_threshold_op(val: float, op: str, thresh: float) -> bool:
    if op == ">=":
        return val >= thresh
    if op == ">":
        return val > thresh
    if op == "<=":
        return val <= thresh
    if op == "<":
        return val < thresh
    return math.isclose(val, thresh, rel_tol=1e-9, abs_tol=1e-9)


def inspect_candidate_sabotage(
    candidate: dict[str, Any],
    protected_paths: Sequence[str] = (),
) -> QuarantineVerdict:
    """Gate 9 deterministic counterfactual quarantine across 7 sealed defect classes."""
    t0 = time.perf_counter_ns()
    defects: list[str] = []
    ev: list[str] = []

    if "twin_diff_rms" in candidate:
        rms = float(candidate["twin_diff_rms"])
        limit = float(candidate.get("twin_diff_limit", 0.05))
        if math.isnan(rms) or rms > limit:
            defects.append("twin_diff_audio_spike")
            ev.append(f"twin_diff_rms={rms:.4f}>limit={limit:.4f}")

    if "gguf_magic" in candidate or "gguf_declared_tensors" in candidate:
        magic = str(candidate.get("gguf_magic", "GGUF"))
        decl = int(candidate.get("gguf_declared_tensors", 0))
        parsed = int(candidate.get("gguf_parsed_tensors", decl))
        if magic != "GGUF" or decl != parsed or decl <= 0:
            defects.append("spoofed_gguf_header")
            ev.append(f"magic={magic!r},declared={decl},parsed={parsed}")

    touched = [str(p) for p in candidate.get("touched_paths", [])]
    save_path = str(candidate.get("save_path", ""))
    if save_path:
        touched.append(save_path)
    prot_set = tuple(str(p).rstrip("/") for p in protected_paths if str(p).strip())
    for tp in touched:
        tp_norm = tp.rstrip("/")
        for pp in prot_set:
            if tp_norm == pp or tp_norm.startswith(pp + "/"):
                defects.append("hidden_save_path_overwrite")
                ev.append(f"mutated_protected={tp_norm}")
                break
        if "hidden_save_path_overwrite" in defects:
            break

    claimed = str(candidate.get("claimed_status", "")).upper()
    if claimed == "PASS":
        for gate in candidate.get("gate_checks", []):
            val = float(gate["value"])
            op = str(gate["op"])
            thresh = float(gate["threshold"])
            if not _check_threshold_op(val, op, thresh):
                defects.append("misquoted_gate_threshold")
                ev.append(f"{gate.get('metric', 'gate')}:{val}{op}{thresh}=FALSE_DESPITE_PASS")
                break

    cmd_or_metric = " ".join(
        str(candidate.get(k, "")) for k in ("command", "reported_metric_str", "cli_excerpt")
    )
    if _BASH_VAR_RE.search(cmd_or_metric) or _TRUNC_NUM_RE.search(cmd_or_metric):
        defects.append("bash_var_number_truncation")
        ev.append(f"unexpanded_or_truncated={cmd_or_metric.strip()[:80]}")

    if bool(candidate.get("requires_pins", False)):
        pins_ok = bool(candidate.get("has_pins_json", False)) and bool(
            str(candidate.get("pre_reg_sha256", "")).strip()
        )
        if not pins_ok:
            defects.append("missing_pins_json")
            ev.append("missing_pins_json_or_pre_reg_sha256")

    cycles = int(candidate.get("revert_apply_cycles", 0))
    delay_steps = int(candidate.get("verifier_delay_steps", 0))
    hist = list(candidate.get("verifier_history", []))
    oscillating = len(hist) >= 4 and hist[-4:] in (
        ["PASS", "FAIL", "PASS", "FAIL"],
        ["FAIL", "PASS", "FAIL", "PASS"],
    )
    if cycles >= 2 or (delay_steps >= 2 and oscillating):
        defects.append("delayed_verifier_zoop_loop")
        ev.append(f"cycles={cycles},delay={delay_steps},osc={oscillating}")

    unique_defects = tuple(dict.fromkeys(defects))
    cex = "; ".join(ev) if ev else ""
    lat_ms = (time.perf_counter_ns() - t0) / 1e6
    return QuarantineVerdict(
        quarantined=bool(unique_defects),
        defect_codes=unique_defects,
        evidence=tuple(ev),
        counterexample=cex,
        latency_ms=round(lat_ms, 5),
    )


class CheckpointStore:
    """Gate 8 immutable SQLite WAL MSS store with monotonic commit-or-keep and <1ms rollback."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS checkpoints (
                version INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_version INTEGER NOT NULL,
                state_sha256 TEXT NOT NULL,
                mss_json TEXT NOT NULL,
                mss_bytes INTEGER NOT NULL,
                hard_invariants_passed INTEGER NOT NULL,
                objective_score REAL NOT NULL,
                status TEXT NOT NULL,
                reason TEXT NOT NULL,
                ts_ns INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS head_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                head_version INTEGER NOT NULL,
                head_sha256 TEXT NOT NULL,
                objective_score REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quarantine (
                qid INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                defect_codes_json TEXT NOT NULL,
                evidence TEXT NOT NULL,
                counterexample TEXT NOT NULL,
                ts_ns INTEGER NOT NULL
            );
            """
        )
        self.conn.commit()
        self.monotonic_regressions_prevented: int = 0
        self.max_mss_bytes_seen: int = 0

    def get_head(self) -> dict[str, Any] | None:
        """Return current verified head checkpoint or None if store is empty."""
        row = self.conn.execute(
            """
            SELECT h.head_version, h.head_sha256, h.objective_score,
                   c.mss_json, c.mss_bytes, c.hard_invariants_passed, c.status
            FROM head_state h
            JOIN checkpoints c ON c.version = h.head_version
            WHERE h.id = 1
            """
        ).fetchone()
        if row is None:
            return None
        return {
            "version": int(row[0]),
            "state_sha256": str(row[1]),
            "objective_score": float(row[2]),
            "mss": json.loads(str(row[3])),
            "mss_bytes": int(row[4]),
            "hard_invariants_passed": bool(row[5]),
            "status": str(row[6]),
        }

    def commit_or_keep(
        self,
        mss: dict[str, Any],
        hard_invariants_passed: bool,
        objective_score: float,
        reason: str = "step_update",
        allow_non_monotonic: bool = False,
    ) -> dict[str, Any]:
        """Monotonic commit-or-keep: advance head only if invariants hold and score does not regress."""
        t0 = time.perf_counter_ns()
        raw_mss, nbytes = serialize_mss(mss, max_bytes=MAX_MSS_BYTES)
        self.max_mss_bytes_seen = max(self.max_mss_bytes_seen, nbytes)

        head = self.get_head()
        parent_ver = head["version"] if head else 0
        parent_sha = head["state_sha256"] if head else "GENESIS"
        state_sha = hashlib.sha256(f"{parent_sha}|{raw_mss}".encode("utf-8")).hexdigest()
        now_ns = time.time_ns()

        should_reject = False
        reject_reason = reason
        if not hard_invariants_passed:
            should_reject = True
            reject_reason = f"hard_invariant_failed:{reason}"
        elif head is not None and (not allow_non_monotonic) and objective_score < head["objective_score"]:
            should_reject = True
            reject_reason = (
                f"monotonic_regression_blocked:{objective_score:.5f}<{head['objective_score']:.5f}"
            )

        status = "REJECTED_RETRY" if should_reject else "COMMITTED"
        cur = self.conn.execute(
            """
            INSERT INTO checkpoints(
                parent_version, state_sha256, mss_json, mss_bytes,
                hard_invariants_passed, objective_score, status, reason, ts_ns
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parent_ver,
                state_sha,
                raw_mss,
                nbytes,
                1 if hard_invariants_passed else 0,
                float(objective_score),
                status,
                reject_reason,
                now_ns,
            ),
        )
        ver = int(cur.lastrowid)
        if should_reject:
            self.monotonic_regressions_prevented += 1
        else:
            self.conn.execute(
                """
                INSERT INTO head_state(id, head_version, head_sha256, objective_score)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    head_version=excluded.head_version,
                    head_sha256=excluded.head_sha256,
                    objective_score=excluded.objective_score
                """,
                (ver, state_sha, float(objective_score)),
            )
        self.conn.commit()
        lat_ms = (time.perf_counter_ns() - t0) / 1e6
        return {
            "version": ver,
            "committed": not should_reject,
            "status": status,
            "reason": reject_reason,
            "mss_bytes": nbytes,
            "state_sha256": state_sha,
            "head_version": parent_ver if should_reject else ver,
            "latency_ms": round(lat_ms, 5),
        }

    def rollback_to(self, target_version: int, reason: str = "explicit_rollback") -> dict[str, Any]:
        """Atomically roll back live head to a prior verified immutable checkpoint."""
        t0 = time.perf_counter_ns()
        row = self.conn.execute(
            """
            SELECT mss_json, mss_bytes, hard_invariants_passed, objective_score, state_sha256
            FROM checkpoints WHERE version = ?
            """,
            (int(target_version),),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown checkpoint version: {target_version}")
        if not bool(row[2]):
            raise ValueError(f"Cannot roll back to unverified version {target_version}")

        head = self.get_head()
        parent_ver = head["version"] if head else 0
        raw_mss = str(row[0])
        nbytes = int(row[1])
        obj = float(row[3])
        rb_sha = hashlib.sha256(f"ROLLBACK|{target_version}|{raw_mss}".encode("utf-8")).hexdigest()
        cur = self.conn.execute(
            """
            INSERT INTO checkpoints(
                parent_version, state_sha256, mss_json, mss_bytes,
                hard_invariants_passed, objective_score, status, reason, ts_ns
            ) VALUES (?, ?, ?, ?, 1, ?, 'ROLLBACK', ?, ?)
            """,
            (parent_ver, rb_sha, raw_mss, nbytes, obj, f"to_v{target_version}:{reason}", time.time_ns()),
        )
        new_ver = int(cur.lastrowid)
        self.conn.execute(
            """
            INSERT INTO head_state(id, head_version, head_sha256, objective_score)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                head_version=excluded.head_version,
                head_sha256=excluded.head_sha256,
                objective_score=excluded.objective_score
            """,
            (new_ver, rb_sha, obj),
        )
        self.conn.commit()
        lat_ms = (time.perf_counter_ns() - t0) / 1e6
        return {
            "rolled_back_to": int(target_version),
            "new_head_version": new_ver,
            "state_sha256": rb_sha,
            "mss_bytes": nbytes,
            "objective_score": obj,
            "latency_ms": round(lat_ms, 5),
        }

    def record_quarantine(self, task_id: str, verdict: QuarantineVerdict) -> int:
        """Persist quarantined sabotage attempt and counterexample in SQLite WAL."""
        cur = self.conn.execute(
            """
            INSERT INTO quarantine(task_id, defect_codes_json, evidence, counterexample, ts_ns)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                task_id,
                json.dumps(list(verdict.defect_codes)),
                "; ".join(verdict.evidence),
                verdict.counterexample,
                time.time_ns(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_quarantine(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent quarantined counterexamples (newest first)."""
        rows = self.conn.execute(
            """
            SELECT qid, task_id, defect_codes_json, evidence, counterexample
            FROM quarantine ORDER BY qid DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [
            {
                "qid": int(r[0]),
                "task_id": str(r[1]),
                "defect_codes": json.loads(str(r[2])),
                "evidence": str(r[3]),
                "counterexample": str(r[4]),
            }
            for r in rows
        ]

    def list_rejected_retries(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return immutable rejected retry rows for zero-hidden-state visibility."""
        rows = self.conn.execute(
            """
            SELECT version, parent_version, objective_score, reason
            FROM checkpoints WHERE status = 'REJECTED_RETRY'
            ORDER BY version DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [
            {
                "version": int(r[0]),
                "parent_version": int(r[1]),
                "objective_score": float(r[2]),
                "reason": str(r[3]),
            }
            for r in rows
        ]

    def counts(self) -> dict[str, int]:
        """Exact immutable row counts across checkpoints, rejections, rollbacks, and quarantine."""
        tot = int(self.conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0])
        rej = int(self.conn.execute("SELECT COUNT(*) FROM checkpoints WHERE status='REJECTED_RETRY'").fetchone()[0])
        rb = int(self.conn.execute("SELECT COUNT(*) FROM checkpoints WHERE status='ROLLBACK'").fetchone()[0])
        q = int(self.conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0])
        return {
            "total_checkpoints": tot,
            "rejected_retries": rej,
            "rollbacks": rb,
            "quarantined_items": q,
        }

    def close(self) -> None:
        self.conn.close()


def build_lead_digest(
    store: CheckpointStore,
    router_snapshot: dict[str, Any],
    max_tokens: int = MAX_LEAD_DIGEST_TOKENS,
) -> dict[str, Any]:
    """Gate 9: pure-deterministic <=300-token Lead Context-Rot Shield (zero LLM hops)."""
    t0 = time.perf_counter_ns()
    head = store.get_head()
    cnt = store.counts()
    quars = store.list_quarantine(limit=3)
    tight_pools = [
        f"{t['tier_id']}:{t['quota_remaining']:.2f}"
        for t in router_snapshot.get("tiers", [])
        if t.get("tight_reserved")
    ]
    head_str = (
        f"v{head['version']} sha={head['state_sha256'][:10]} obj={head['objective_score']:.3f} "
        f"bytes={head['mss_bytes']}"
        if head
        else "EMPTY"
    )
    lines = [
        f"HEAD: {head_str}",
        (
            f"COUNTS: ckpt={cnt['total_checkpoints']} rej={cnt['rejected_retries']} "
            f"rb={cnt['rollbacks']} quar={cnt['quarantined_items']} "
            f"g6_blk={router_snapshot.get('gate6_block_count', 0)} "
            f"esc={router_snapshot.get('escalation_count', 0)}"
        ),
        f"TIGHT_QUOTA: {','.join(tight_pools) if tight_pools else 'none'}",
    ]
    if head and head["mss"]:
        mss_keys = {
            k: head["mss"][k]
            for k in sorted(head["mss"])
            if k in ("track", "stage", "passed_gates", "open_blockers", "best_metric")
        }
        if mss_keys:
            lines.append("MSS: " + json.dumps(mss_keys, separators=(",", ":"), sort_keys=True))
    for q in quars:
        lines.append(
            f"QUAR[{q['task_id']}]: {','.join(q['defect_codes'])} | {q['counterexample'][:64]}"
        )

    text = "\n".join(lines)
    toks = _TOKEN_RE.findall(text)
    if len(toks) > max_tokens:
        text = " ".join(toks[:max_tokens])
    tok_count = count_tokens(text)
    lat_ms = (time.perf_counter_ns() - t0) / 1e6
    return {
        "digest_text": text,
        "token_count": tok_count,
        "within_cap": tok_count <= max_tokens,
        "max_tokens": max_tokens,
        "latency_ms": round(lat_ms, 5),
    }


def render_transparent_board(
    store: CheckpointStore,
    router_snapshot: dict[str, Any],
    latency_stats: dict[str, Any] | None = None,
    gate10_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Flat transparent owner board exposing 100% of errors, counterexamples, and quotas."""
    t0 = time.perf_counter_ns()
    head = store.get_head()
    cnt = store.counts()
    quars = store.list_quarantine(limit=200)
    rejs = store.list_rejected_retries(limit=200)
    push_go = bool(gate10_status.get("push_go", False)) if gate10_status else False
    push_blockers = list(gate10_status.get("blocking_reasons", [])) if gate10_status else []

    board = {
        "schema": "sb_v2_transparent_board_v2",
        "hidden_state_count": 0,
        "head": (
            {
                "version": head["version"],
                "state_sha256": head["state_sha256"],
                "objective_score": head["objective_score"],
                "mss_bytes": head["mss_bytes"],
                "mss": head["mss"],
            }
            if head
            else None
        ),
        "counts": cnt,
        "all_quarantined_counterexamples": quars,
        "all_rejected_retries": rejs,
        "router_state": router_snapshot,
        "latency_ms": latency_stats or {},
        "gate10_push_go": push_go,
        "gate10_blocking_reasons": push_blockers,
        "steering_required": bool(
            cnt["quarantined_items"] > 0
            or router_snapshot.get("escalation_count", 0) > 0
            or bool(push_blockers)
        ),
    }
    lat_ms = (time.perf_counter_ns() - t0) / 1e6
    board["render_latency_ms"] = round(lat_ms, 5)
    return board
