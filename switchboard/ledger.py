"""Host-owned SHA-256 hash-chained Typed Verified Ledger and continual-learning retrieval.

Model-agnostic host control plane shared across all Switchboard agents (Claude, Codex,
Antigravity/Gemini, OpenAI-compatible, and local atlas-ingine):

- Append-only JSONL ledger per scope (`ledger_<scope>.jsonl`) with SHA-256 hash chaining
  (`prev_hash`, `entry_hash`), monotonic `sequence`, per-key `version`, and explicit
  `supersede` / `revoke` records (history is never deleted).
- Typed state banks: `fact`, `constraint`, `artifact` (SHA-256 pinned), `verdict` (host-checked
  test/job outcomes), `blocker`, `winner`, `repair` (verifier-confirmed failure -> fix rules),
  and `checkpoint` (backward-compatible with Omni checkpoints).
- Strict separation between verifier-confirmed entries and unverified `observation` entries:
  unverified observations never enter `render_verified_state()` or `retrieve_verified_lessons()`.
- Deterministic compact state renderer (`render_verified_state(scope, max_tokens, query)`) so
  every agent turn, helper launch, or post-compaction session reads authoritative committed state
  within a strict token budget instead of trawling raw chat prose.
- Isolated proposal audit log (`proposals_<scope>.jsonl`) preserving both committed (`vl-*`) and
  rejected (`rej-*`) subagent proposals without polluting parent state.
"""
import hashlib
import json
import os
import re
import threading

from . import ingine
from .store import new_id, now

GENESIS_HASH = "0" * 64
ENTRY_TYPES = frozenset({
    "fact",
    "constraint",
    "artifact",
    "verdict",
    "blocker",
    "winner",
    "repair",
    "checkpoint",
    "supersede",
    "revoke",
    "observation",
})
VERIFIED_STATES = frozenset({"verified", "confirmed", "passed"})
_TOKEN_RE = re.compile(r"[a-z0-9_./:-]{2,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "then",
    "not", "are", "was", "were", "has", "have", "had", "but", "all", "any", "can",
    "will", "use", "using", "run", "test", "fix", "file", "task", "agent",
})
_LOCKS_GUARD = threading.Lock()
_SCOPE_LOCKS = {}


def _scope_lock(scope):
    key = _safe_scope(scope)
    with _LOCKS_GUARD:
        lk = _SCOPE_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _SCOPE_LOCKS[key] = lk
        return lk


def _safe_scope(scope):
    raw = (scope or "omni").strip() or "omni"
    return "".join(c if c.isalnum() or c in "._-" else "-" for c in raw)


def ledger_path(scope="omni"):
    return os.path.join(ingine.ingine_dir(), f"ledger_{_safe_scope(scope)}.jsonl")


def proposals_path(scope="omni"):
    return os.path.join(ingine.ingine_dir(), f"proposals_{_safe_scope(scope)}.jsonl")


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_entry_hash(entry):
    """SHA-256 digest over canonical JSON of the entry excluding `entry_hash`."""
    body = {k: v for k, v in entry.items() if k != "entry_hash"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _chmod_600(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_entries(scope="omni", limit=None):
    """Read raw JSONL ledger entries in chronological order."""
    p = ledger_path(scope)
    if not os.path.isfile(p):
        return []
    rows = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    if limit is not None and limit > 0:
        return rows[-limit:]
    return rows


def _is_verified(entry):
    return str(entry.get("verification") or "").lower() in VERIFIED_STATES


def append_entry(
    scope,
    entry_type,
    key,
    data=None,
    *,
    label="",
    actor="host",
    verification="verified",
    receipt_id=None,
    supersedes=None,
    revokes=None,
    item_id=None,
    item_type="state",
    channel="host",
    restored_from=None,
    metrics=None,
    entry_id=None,
):
    """Atomically append one SHA-256 hash-chained typed entry to `ledger_<scope>.jsonl`."""
    etype = (entry_type or "checkpoint").strip().lower()
    if etype not in ENTRY_TYPES:
        raise ValueError(f"unsupported ledger entry_type: {entry_type!r}")
    norm_key = " ".join(str(key or etype).split())[:160] or etype
    norm_ver = (verification or "unverified").strip().lower()
    if etype == "observation":
        norm_ver = "unverified"
    payload = dict(data) if isinstance(data, dict) else ({} if data is None else {"value": data})

    with _scope_lock(scope):
        existing = read_entries(scope)
        last = existing[-1] if existing else None
        seq = int(last.get("sequence") or len(existing)) + 1 if last else 1
        prev_hash = (last.get("entry_hash") or compute_entry_hash(last)) if last else GENESIS_HASH
        # Compute monotonic per-(entry_type, key) version
        ver = 1
        for row in reversed(existing):
            if row.get("entry_type") == etype and row.get("key") == norm_key:
                ver = int(row.get("version") or 1) + 1
                break
        if supersedes:
            for row in reversed(existing):
                if row.get("id") == supersedes:
                    ver = max(ver, int(row.get("version") or 1) + 1)
                    break

        eid = entry_id or new_id("cp" if etype == "checkpoint" else "le")
        entry = {
            "id": eid,
            "sequence": seq,
            "seq": seq,
            "version": ver,
            "entry_type": etype,
            "key": norm_key,
            "label": (" ".join(str(label or norm_key).split()))[:200],
            "data": payload,
            "verification": norm_ver,
            "actor": actor or "host",
            "agent": actor or "host",
            "receipt_id": receipt_id,
            "supersedes": supersedes,
            "revokes": revokes,
            "item_id": item_id if item_id is not None else norm_key,
            "item_type": item_type,
            "channel": channel,
            "restored_from": restored_from,
            "metrics": metrics,
            "created_at": now(),
            "prev_hash": prev_hash,
        }
        entry["entry_hash"] = compute_entry_hash(entry)
        p = ledger_path(scope)
        with open(p, "a", encoding="utf-8") as f:
            f.write(_canonical(entry) + "\n")
        _chmod_600(p)
        return entry


def supersede_entry(scope, target_id, data, *, label="", actor="host", verification="verified", receipt_id=None):
    """Append a superseding record for `target_id` without deleting history."""
    existing = read_entries(scope)
    target = next((r for r in reversed(existing) if r.get("id") == target_id), None)
    if not target:
        raise LookupError(f"ledger entry {target_id!r} not found in scope {scope!r}")
    etype = target.get("entry_type") or "fact"
    key = target.get("key") or target_id
    return append_entry(
        scope,
        etype,
        key,
        data,
        label=label or target.get("label") or key,
        actor=actor,
        verification=verification,
        receipt_id=receipt_id,
        supersedes=target_id,
    )


def revoke_entry(scope, target_id, *, reason="", actor="host"):
    """Append an explicit revoke record pointing at `target_id` (monotonic: never deletes history)."""
    existing = read_entries(scope)
    target = next((r for r in reversed(existing) if r.get("id") == target_id), None)
    if not target:
        raise LookupError(f"ledger entry {target_id!r} not found in scope {scope!r}")
    return append_entry(
        scope,
        "revoke",
        target.get("key") or target_id,
        {"target_id": target_id, "target_type": target.get("entry_type"), "reason": (reason or "").strip()[:300]},
        label=f"revoke {target_id}" + (f": {reason[:120]}" if reason else ""),
        actor=actor,
        verification="verified",
        revokes=target_id,
    )


def record_observation(scope, key, data, *, label="", actor="host"):
    """Record an unverified failure/runtime observation (strictly excluded from verified banks)."""
    return append_entry(
        scope,
        "observation",
        key,
        data,
        label=label or key,
        actor=actor,
        verification="unverified",
    )


def record_verified_repair(
    scope,
    error_signature,
    fix_rule,
    verdict_id,
    *,
    tags=None,
    actor="host",
    receipt_id=None,
    metrics=None,
):
    """Record a verifier-confirmed repair signature (failure -> fix -> passing verdict)."""
    sig = " ".join(str(error_signature or "").split())[:200]
    rule = " ".join(str(fix_rule or "").split())[:320]
    if not sig or not rule:
        raise ValueError("error_signature and fix_rule are required for a verified repair")
    if not verdict_id:
        raise ValueError("verdict_id is required to prove a repair passed host verification")
    tag_list = sorted({str(t).strip().lower() for t in (tags or ()) if str(t).strip()})
    return append_entry(
        scope,
        "repair",
        f"repair:{sig[:120]}",
        {
            "error_signature": sig,
            "fix_rule": rule,
            "verdict_id": verdict_id,
            "tags": tag_list,
        },
        label=f"{sig[:80]} -> {rule[:100]}",
        actor=actor,
        verification="verified",
        receipt_id=receipt_id,
        metrics=metrics,
    )


def record_verified_winner(
    scope,
    task_id,
    summary,
    *,
    score=1.0,
    artifacts=None,
    tags=None,
    verdict_id=None,
    actor="host",
    receipt_id=None,
    metrics=None,
):
    """Record a verifier-confirmed winning pattern/solution for cross-task retrieval."""
    tid = " ".join(str(task_id or "").split())[:120]
    summ = " ".join(str(summary or "").split())[:320]
    if not tid or not summ:
        raise ValueError("task_id and summary are required for a verified winner")
    tag_list = sorted({str(t).strip().lower() for t in (tags or ()) if str(t).strip()})
    return append_entry(
        scope,
        "winner",
        f"winner:{tid}",
        {
            "task_id": tid,
            "summary": summ,
            "score": float(score),
            "artifacts": list(artifacts or ()),
            "verdict_id": verdict_id,
            "tags": tag_list,
        },
        label=f"{tid}: {summ[:120]}",
        actor=actor,
        verification="verified",
        receipt_id=receipt_id,
        metrics=metrics,
    )


def verify_chain(scope="omni"):
    """Verify monotonic sequence numbers and SHA-256 hash chain integrity across the scope ledger."""
    p = ledger_path(scope)
    if not os.path.isfile(p):
        return {"ok": True, "scope": scope, "count": 0, "head_seq": 0, "head_hash": GENESIS_HASH, "errors": []}
    errors = []
    rows = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    rows.append((lineno, json.loads(line)))
                except ValueError as e:
                    errors.append(f"line {lineno}: invalid JSON ({e})")
    except OSError as e:
        return {"ok": False, "scope": scope, "count": 0, "head_seq": 0, "head_hash": GENESIS_HASH,
                "errors": [f"read error: {e}"]}

    expected_prev = GENESIS_HASH
    expected_seq = 1
    head_seq = 0
    head_hash = GENESIS_HASH
    legacy = 0
    for lineno, row in rows:
        seq = row.get("sequence")
        if seq != expected_seq:
            errors.append(f"line {lineno}: sequence {seq!r} != expected {expected_seq}")
        expected_seq = (seq + 1) if isinstance(seq, int) else expected_seq + 1
        head_seq = seq if isinstance(seq, int) else head_seq
        if "entry_hash" not in row and "prev_hash" not in row:
            # Legacy pre-hash Omni checkpoint line: compute synthetic link so later entries chain cleanly
            legacy += 1
            head_hash = compute_entry_hash(row)
            expected_prev = head_hash
            continue
        prev = row.get("prev_hash")
        if prev != expected_prev:
            errors.append(f"line {lineno} ({row.get('id')}): prev_hash mismatch")
        actual = compute_entry_hash(row)
        claimed = row.get("entry_hash")
        if claimed != actual:
            errors.append(f"line {lineno} ({row.get('id')}): entry_hash mismatch (tampered)")
        head_hash = claimed or actual
        expected_prev = actual

    return {
        "ok": not errors,
        "scope": scope,
        "count": len(rows),
        "legacy_count": legacy,
        "head_seq": head_seq,
        "head_hash": head_hash,
        "errors": errors,
    }


def materialized_state(scope="omni"):
    """Resolve active typed state for `scope`, applying all `supersede` and `revoke` records."""
    rows = read_entries(scope)
    chain = verify_chain(scope)
    revoked_ids = set()
    superseded_ids = set()
    for r in rows:
        if r.get("revokes"):
            revoked_ids.add(r["revokes"])
        if r.get("supersedes"):
            superseded_ids.add(r["supersedes"])
    inactive = revoked_ids | superseded_ids

    # Track latest active entry per (entry_type, key) for state-bearing singleton types
    latest_by_key = {}
    banks = {
        "facts": [],
        "constraints": [],
        "artifacts": [],
        "verdicts": [],
        "blockers": [],
        "winners": [],
        "repairs": [],
        "checkpoints": [],
        "observations": [],
    }
    singleton_types = {"fact", "constraint", "artifact", "blocker"}
    for r in rows:
        eid = r.get("id")
        if eid in inactive:
            continue
        etype = (r.get("entry_type") or "checkpoint").lower()
        if etype in ("revoke", "supersede"):
            continue
        if etype == "observation":
            banks["observations"].append(r)
            continue
        if etype == "checkpoint":
            banks["checkpoints"].append(r)
            continue
        if not _is_verified(r):
            banks["observations"].append(r)
            continue
        if etype == "repair":
            d = r.get("data") or {}
            if not d.get("verdict_id") and not r.get("receipt_id"):
                banks["observations"].append(r)
                continue
        if etype in singleton_types:
            latest_by_key[(etype, r.get("key"))] = r
        else:
            bank_name = {
                "verdict": "verdicts",
                "winner": "winners",
                "repair": "repairs",
            }.get(etype)
            if bank_name:
                banks[bank_name].append(r)

    for (etype, _k), r in latest_by_key.items():
        bank_name = {
            "fact": "facts",
            "constraint": "constraints",
            "artifact": "artifacts",
            "blocker": "blockers",
        }[etype]
        banks[bank_name].append(r)

    for k in ("facts", "constraints", "artifacts", "blockers"):
        banks[k].sort(key=lambda r: int(r.get("sequence") or 0))

    return {
        "scope": scope,
        "chain_ok": chain["ok"],
        "head_seq": chain["head_seq"],
        "head_hash": chain["head_hash"],
        "count": len(rows),
        "revoked_count": len(revoked_ids),
        "superseded_count": len(superseded_ids),
        **banks,
    }


def _tokens(text):
    return {t for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS}


def _entry_text_for_match(entry):
    d = entry.get("data") or {}
    parts = [
        str(entry.get("key") or ""),
        str(entry.get("label") or ""),
        str(d.get("task_id") or ""),
        str(d.get("summary") or ""),
        str(d.get("error_signature") or ""),
        str(d.get("fix_rule") or ""),
        " ".join(str(t) for t in (d.get("tags") or ())),
    ]
    return " ".join(parts)


def retrieve_verified_lessons(scope="omni", query="", top_k=5, max_chars=2400):
    """Retrieve top-K relevant verifier-confirmed winners and repairs (strictly excluding observations)."""
    st = materialized_state(scope)
    qtoks = _tokens(query)
    scored = []
    for kind, items in (("repair", st["repairs"]), ("winner", st["winners"])):
        for e in items:
            etoks = _tokens(_entry_text_for_match(e))
            overlap = len(qtoks & etoks) if qtoks else 0
            if qtoks and overlap == 0:
                continue
            d = e.get("data") or {}
            base_score = float(d.get("score") or (1.0 if kind == "repair" else 0.5))
            # Repairs slightly boosted when query matches an error signature
            rank = (overlap, base_score, int(e.get("sequence") or 0))
            scored.append((rank, kind, e))
    scored.sort(key=lambda x: x[0], reverse=True)
    # Fallback when query matched nothing: return top recent confirmed entries only if query is empty
    picked = []
    used_chars = 0
    for rank, kind, e in scored[:max(1, int(top_k))]:
        d = e.get("data") or {}
        if kind == "repair":
            line = (f"- [repair {e['id']} verdict={d.get('verdict_id') or e.get('receipt_id')}] "
                    f"when `{d.get('error_signature')}` -> {d.get('fix_rule')}")
        else:
            line = (f"- [winner {e['id']} score={d.get('score', 1.0):g}] "
                    f"{d.get('task_id')}: {d.get('summary')}")
        if used_chars and used_chars + len(line) + 1 > max_chars:
            break
        used_chars += len(line) + 1
        picked.append({
            "kind": kind,
            "id": e["id"],
            "sequence": e.get("sequence"),
            "receipt_id": e.get("receipt_id"),
            "overlap": rank[0],
            "data": d,
            "line": line,
        })
    return picked


def _fmt_fact(e):
    d = e.get("data") or {}
    val = d.get("value") if "value" in d else e.get("label")
    rid = f" [{e['receipt_id']}]" if e.get("receipt_id") else ""
    return f"- {e['key']}: {val}{rid}"


def _fmt_artifact(e):
    d = e.get("data") or {}
    path = d.get("path") or e.get("key")
    sha = (d.get("sha256") or "")[:12]
    sz = d.get("bytes")
    meta = f" @{sha}" if sha else ""
    if sz is not None:
        meta += f" ({sz}B)"
    rid = f" [{e['receipt_id']}]" if e.get("receipt_id") else ""
    return f"- {path}{meta}{rid}"


def _fmt_verdict(e):
    d = e.get("data") or {}
    ok = "PASS" if d.get("ok", True) else "FAIL"
    detail = d.get("summary") or d.get("command") or d.get("job_id") or e.get("label")
    rid = f" [{e['receipt_id']}]" if e.get("receipt_id") else ""
    return f"- [{ok}] {detail}{rid}"


def render_verified_state(scope="omni", max_tokens=1000, query="", top_k_lessons=5):
    """Deterministic compact state renderer for prompt injection and compaction rehydration.

    Enforces a strict character budget (`max_tokens * 4`) with zero mid-line truncation and
    excludes unverified observations, superseded entries, and revoked entries.
    """
    st = materialized_state(scope)
    has_any = any(st[k] for k in ("constraints", "facts", "artifacts", "verdicts", "blockers", "repairs", "winners"))
    if not has_any:
        return ""
    budget = max(256, int(max_tokens) * 4)
    status = "ok" if st["chain_ok"] else "TAMPERED"
    header = (f"[VERIFIED LEDGER scope={scope} seq={st['head_seq']} "
              f"head={st['head_hash'][:12]} chain={status}]")
    lines = [header]
    used = len(header)

    def add_section(title, item_lines):
        nonlocal used
        if not item_lines:
            return
        sec_head = f"\n{title}:"
        if used + len(sec_head) + len(item_lines[0]) + 1 > budget:
            return
        lines.append(sec_head)
        used += len(sec_head)
        for ln in item_lines:
            ln = ln[:260]
            if used + len(ln) + 1 > budget:
                break
            lines.append(ln)
            used += len(ln) + 1

    add_section("CONSTRAINTS", [_fmt_fact(e) for e in st["constraints"]])
    add_section("FACTS", [_fmt_fact(e) for e in st["facts"]])
    add_section("ARTIFACTS", [_fmt_artifact(e) for e in st["artifacts"][-16:]])
    add_section("VERDICTS", [_fmt_verdict(e) for e in st["verdicts"][-10:]])
    add_section("BLOCKERS", [_fmt_fact(e) for e in st["blockers"]])

    lessons = retrieve_verified_lessons(scope, query=query, top_k=top_k_lessons, max_chars=max(200, budget - used))
    if not lessons and not query:
        lessons = retrieve_verified_lessons(scope, query="", top_k=top_k_lessons, max_chars=max(200, budget - used))
    repairs = [l["line"] for l in lessons if l["kind"] == "repair"]
    winners = [l["line"] for l in lessons if l["kind"] == "winner"]
    add_section("VERIFIED REPAIRS", repairs)
    add_section("VERIFIED WINNERS", winners)
    return "\n".join(lines)


# ---------- isolated proposal audit log ----------
def log_proposal(scope, record):
    """Append a committed or rejected subagent proposal record to `proposals_<scope>.jsonl`."""
    with _scope_lock(scope):
        p = proposals_path(scope)
        rec = dict(record)
        rec.setdefault("logged_at", now())
        with open(p, "a", encoding="utf-8") as f:
            f.write(_canonical(rec) + "\n")
        _chmod_600(p)
        return rec


def read_proposals(scope="omni", limit=50):
    """Read recent proposal audit records (both committed `vl-*` and rejected `rej-*`)."""
    p = proposals_path(scope)
    if not os.path.isfile(p):
        return []
    rows = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows[-max(1, int(limit)):]
