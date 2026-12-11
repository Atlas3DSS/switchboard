"""Counterfactual Branching / Fractal 5->3->2->1 Search Orchestrator for API and local agents.

Host-level fan-out/prune primitive that works across any model provider:

1. Freezes ONE deterministic prompt + Verified Ledger prefix (`prefix_sha256`) before stage 1 so
   all parallel branches share an identical prefix (maximizing provider prompt-cache hits).
2. Runs configurable pruning stages (default `(5, 3, 2, 1)`): each stage executes `k` isolated
   parallel branches (`ThreadPoolExecutor`, isolated per-branch workdir), grades each branch with
   an external executable or callable verifier, and prunes to the next stage's survivor count.
3. Enforces monotonic commit-or-keep semantics: a passing higher-scoring branch is never replaced
   by a failing or lower-scoring later candidate.
4. Commits ONLY the verified winning artifact + extracted failure->fix repair lessons into the
   parent Verified Ledger through the Zero-Trust Commit Gate (`claims.verify_proposal`). Rejected
   branch traces remain strictly isolated in `$STATE/ingine/branches/<id>.json`.
"""
import concurrent.futures
import hashlib
import json
import os
import shlex
import subprocess
import tempfile

from . import claims, collar, ingine, ledger
from .store import new_id, now

DEFAULT_STAGES = (5, 3, 2, 1)
MAX_STAGES = 6
MAX_BRANCHES_PER_STAGE = 16
MAX_CMD_TIMEOUT_S = 120


def branches_dir():
    d = os.path.join(ingine.ingine_dir(), "branches")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _search_path(search_id):
    safe = "".join(c if c.isalnum() or c in "._-" else "-" for c in str(search_id or ""))
    return os.path.join(branches_dir(), f"{safe}.json")


def _normalize_stages(stages):
    if isinstance(stages, str):
        parts = [int(x.strip()) for x in stages.replace("->", ",").split(",") if x.strip()]
    elif isinstance(stages, (list, tuple)):
        parts = [int(x) for x in stages]
    else:
        parts = list(DEFAULT_STAGES)
    if not parts or len(parts) > MAX_STAGES or any(k < 1 or k > MAX_BRANCHES_PER_STAGE for k in parts):
        raise ValueError(f"stages must be 1..{MAX_STAGES} positive ints <= {MAX_BRANCHES_PER_STAGE} (e.g. 5,3,2,1)")
    return tuple(parts)


def _build_frozen_prefix(scope, task, max_tokens=800):
    state_block = ledger.render_verified_state(scope, max_tokens=max_tokens, query=task)
    parts = []
    if state_block:
        parts.append(state_block)
    parts.append(f"[FROZEN TASK]\n{task.strip()}")
    prefix = "\n\n".join(parts)
    digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()
    return prefix, digest


def _shell_runner(branch_cmd, timeout_s=60):
    argv = list(branch_cmd) if isinstance(branch_cmd, list) else shlex.split(str(branch_cmd))

    def _run(ctx):
        env = dict(os.environ)
        env["SB_BRANCH_ID"] = ctx["branch_id"]
        env["SB_BRANCH_STAGE"] = str(ctx["stage"])
        env["SB_BRANCH_INDEX"] = str(ctx["index"])
        env["SB_BRANCH_WORKDIR"] = ctx["workdir"]
        env["SB_PREFIX_SHA256"] = ctx["prefix_sha256"]
        env["SB_BRANCH_FEEDBACK"] = ctx.get("feedback") or ""
        p = subprocess.run(
            argv,
            cwd=ctx["workdir"],
            input=ctx["frozen_prefix"],
            capture_output=True,
            text=True,
            env=env,
            timeout=max(1, min(int(timeout_s), MAX_CMD_TIMEOUT_S)),
        )
        out = (p.stdout or "").strip()
        try:
            parsed = json.loads(out) if out.startswith("{") else {}
        except ValueError:
            parsed = {}
        return {
            "exit_code": p.returncode,
            "summary": parsed.get("summary") or out[-400:] or f"branch {ctx['branch_id']} exit={p.returncode}",
            "files": parsed.get("files") or [],
            "commands": parsed.get("commands") or [],
            "fix_rule": parsed.get("fix_rule") or "",
            "mutations": parsed.get("mutations") or {},
            "stdout_tail": out[-800:],
            "stderr_tail": (p.stderr or "")[-800:],
        }

    return _run


def _shell_verifier(verify_cmd, timeout_s=60):
    argv = list(verify_cmd) if isinstance(verify_cmd, list) else shlex.split(str(verify_cmd))

    def _verify(candidate, ctx):
        env = dict(os.environ)
        env["SB_BRANCH_ID"] = ctx["branch_id"]
        env["SB_BRANCH_WORKDIR"] = ctx["workdir"]
        env["SB_PREFIX_SHA256"] = ctx["prefix_sha256"]
        p = subprocess.run(
            argv,
            cwd=ctx["workdir"],
            input=json.dumps(candidate, ensure_ascii=False),
            capture_output=True,
            text=True,
            env=env,
            timeout=max(1, min(int(timeout_s), MAX_CMD_TIMEOUT_S)),
        )
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        parsed = {}
        if out.startswith("{"):
            try:
                parsed = json.loads(out)
            except ValueError:
                parsed = {}
        ok = bool(parsed.get("ok")) if "ok" in parsed else (p.returncode == 0)
        score = float(parsed.get("score", 1.0 if ok else 0.0))
        sig = parsed.get("error_signature") or ("" if ok else (err.splitlines()[-1] if err else f"exit:{p.returncode}"))
        return {
            "ok": ok,
            "score": score,
            "error_signature": str(sig)[:200],
            "error_detail": str(parsed.get("error_detail") or err[-400:] or out[-400:]),
            "files": parsed.get("files") if "files" in parsed else (candidate.get("files") or []),
            "commands": parsed.get("commands") if "commands" in parsed else (candidate.get("commands") or []),
            "summary": parsed.get("summary") or candidate.get("summary") or "",
            "fix_rule": parsed.get("fix_rule") or candidate.get("fix_rule") or "",
        }

    return _verify


def _candidate_rank(rec):
    return (1 if rec["ok"] else 0, float(rec["score"]), -int(rec["index"]))


def run_branch_search(
    hub,
    scope,
    task,
    *,
    stages=DEFAULT_STAGES,
    verifier=None,
    runner=None,
    branch_cmd=None,
    verify_cmd=None,
    base_cwd=None,
    max_tokens=800,
    commit_to_ledger=True,
    max_workers=None,
    actor="host",
    tags=None,
    timeout_s=60,
    on_stage=None,
):
    """Execute a multi-stage counterfactual branch search (default 5->3->2->1) with host verification."""
    if hub is not None and actor not in (None, "owner", "system", "host"):
        collar.check_egress(hub, actor, "branch", byte_len=len(str(task or "").encode("utf-8")))
    task = (task or "").strip()
    if not task:
        raise ValueError("task is required for branch search")
    stage_plan = _normalize_stages(stages)
    run_fn = runner or (_shell_runner(branch_cmd, timeout_s=timeout_s) if branch_cmd else None)
    ver_fn = verifier or (_shell_verifier(verify_cmd, timeout_s=timeout_s) if verify_cmd else None)
    if run_fn is None or ver_fn is None:
        raise ValueError("both runner (or branch_cmd) and verifier (or verify_cmd) are required")

    search_id = new_id("br")
    frozen_prefix, prefix_sha256 = _build_frozen_prefix(scope, task, max_tokens=max_tokens)
    work_root = tempfile.mkdtemp(prefix=f"sb-branch-{search_id}-", dir=base_cwd if base_cwd and os.path.isdir(base_cwd) else None)

    stages_log = []
    survivors = []  # list of previous-stage branch records carried forward
    best_passing = None  # monotonic commit-or-keep best passing candidate across all stages
    failure_signatures = []  # observed failure signatures across pruned/failed branches

    def _exec_one(stage_idx, b_idx, parent_rec):
        bid = f"{search_id}-s{stage_idx}-b{b_idx}"
        wdir = os.path.join(work_root, f"s{stage_idx}_b{b_idx}")
        os.makedirs(wdir, exist_ok=True)
        feedback = ""
        lineage_errors = list(parent_rec.get("lineage_errors") or []) if parent_rec else []
        if parent_rec:
            if not parent_rec["ok"] and parent_rec.get("error_signature"):
                feedback = (f"Previous attempt failed with `{parent_rec['error_signature']}`: "
                            f"{parent_rec.get('error_detail', '')[:300]}")
            elif parent_rec["ok"]:
                feedback = (f"Improve or preserve passing parent score={parent_rec['score']:g}: "
                            f"{parent_rec.get('summary', '')[:240]}")
        ctx = {
            "search_id": search_id,
            "branch_id": bid,
            "scope": scope,
            "stage": stage_idx,
            "index": b_idx,
            "task": task,
            "frozen_prefix": frozen_prefix,
            "prefix_sha256": prefix_sha256,
            "feedback": feedback,
            "parent_branch_id": parent_rec["branch_id"] if parent_rec else None,
            "parent_summary": parent_rec.get("summary") if parent_rec else None,
            "lineage_errors": lineage_errors,
            "workdir": wdir,
        }
        try:
            cand = run_fn(ctx) or {}
            if not isinstance(cand, dict):
                cand = {"summary": str(cand)}
        except Exception as e:
            cand = {"summary": f"runner exception: {e}", "error": str(e)}
            grade = {"ok": False, "score": -1.0, "error_signature": f"runner:{type(e).__name__}",
                     "error_detail": str(e)}
        else:
            try:
                grade = ver_fn(cand, ctx) or {}
            except Exception as e:
                grade = {"ok": False, "score": -1.0, "error_signature": f"verifier:{type(e).__name__}",
                         "error_detail": str(e)}

        ok = bool(grade.get("ok"))
        score = float(grade.get("score", 1.0 if ok else 0.0))
        err_sig = str(grade.get("error_signature") or "").strip()[:200]
        err_det = str(grade.get("error_detail") or "").strip()[:400]
        next_errors = list(lineage_errors)
        if not ok and err_sig and err_sig not in next_errors:
            next_errors.append(err_sig)

        return {
            "branch_id": bid,
            "stage": stage_idx,
            "index": b_idx,
            "parent_branch_id": ctx["parent_branch_id"],
            "prefix_sha256": prefix_sha256,
            "workdir": wdir,
            "ok": ok,
            "score": score,
            "error_signature": err_sig,
            "error_detail": err_det,
            "summary": str(grade.get("summary") or cand.get("summary") or "")[:320],
            "fix_rule": str(grade.get("fix_rule") or cand.get("fix_rule") or "")[:320],
            "files": list(grade.get("files") if "files" in grade else (cand.get("files") or [])),
            "commands": list(grade.get("commands") if "commands" in grade else (cand.get("commands") or [])),
            "mutations": dict(cand.get("mutations") or {}) if isinstance(cand.get("mutations"), dict) else {},
            "lineage_errors": next_errors,
        }

    for stage_idx, width in enumerate(stage_plan):
        workers = max(1, min(int(max_workers or width), width))
        # Map each slot in this stage to a survivor from the previous stage (round-robin if fewer)
        parents = [survivors[i % len(survivors)] if survivors else None for i in range(width)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_exec_one, stage_idx, i, parents[i]) for i in range(width)]
            results = [f.result() for f in futs]

        ranked = sorted(results, key=_candidate_rank, reverse=True)
        for r in ranked:
            if not r["ok"] and r["error_signature"]:
                failure_signatures.append(r["error_signature"])
            if r["ok"]:
                # Monotonic commit-or-keep: only advance best_passing if strictly better score (or first passing)
                if best_passing is None or r["score"] > best_passing["score"]:
                    best_passing = r

        keep_n = stage_plan[stage_idx + 1] if stage_idx + 1 < len(stage_plan) else 1
        kept = ranked[:keep_n]
        pruned = ranked[keep_n:]
        stages_log.append({
            "stage": stage_idx,
            "width": width,
            "passing": sum(1 for r in ranked if r["ok"]),
            "kept": [r["branch_id"] for r in kept],
            "pruned": [r["branch_id"] for r in pruned],
            "branches": [
                {k: r[k] for k in ("branch_id", "parent_branch_id", "ok", "score", "error_signature", "summary", "prefix_sha256")}
                for r in ranked
            ],
        })
        if on_stage is not None:
            try:
                on_stage({
                    "id": search_id,
                    "scope": scope,
                    "task": task[:200],
                    "stage": stage_idx + 1,
                    "total_stages": len(stage_plan),
                    "stages_plan": list(stage_plan),
                    "width": width,
                    "passing": sum(1 for r in ranked if r["ok"]),
                    "best_score": best_passing["score"] if best_passing else None,
                    "best_branch": best_passing["branch_id"] if best_passing else None,
                    "prefix_sha256": prefix_sha256,
                    "state": "running",
                })
            except Exception:
                pass
        survivors = kept

    # Extract verifier-confirmed repairs when the winning candidate resolved observed failures
    extracted_repairs = []
    if best_passing is not None:
        resolved_sigs = list(dict.fromkeys(best_passing.get("lineage_errors") or failure_signatures))
        fix_rule = best_passing.get("fix_rule") or best_passing.get("summary")
        if resolved_sigs and fix_rule:
            for sig in resolved_sigs[:3]:
                extracted_repairs.append({
                    "error_signature": sig,
                    "fix_rule": fix_rule,
                    "tags": list(tags or ()),
                })

    commit_result = None
    if best_passing is not None and commit_to_ledger:
        muts = dict(best_passing.get("mutations") or {})
        winners = list(muts.get("winners") or [])
        winners.append({
            "task_id": search_id,
            "summary": best_passing["summary"] or task[:200],
            "score": best_passing["score"],
            "tags": list(tags or ()),
        })
        muts["winners"] = winners
        if extracted_repairs:
            muts["repairs"] = list(muts.get("repairs") or []) + extracted_repairs
        has_host_proof = bool(best_passing.get("files") or best_passing.get("commands"))
        commit_result = claims.verify_proposal(
            hub,
            scope,
            {
                "claim": f"branch search {search_id} winner {best_passing['branch_id']}: {best_passing['summary'] or task[:140]}",
                "cwd": best_passing["workdir"],
                "files": best_passing.get("files") or [],
                "commands": best_passing.get("commands") or [],
                "mutations": muts,
            },
            actor=actor,
            # External verifier already graded this branch; allow commit when no separate files/commands were declared
            allow_host_assert=not has_host_proof,
        )
    elif best_passing is None and commit_to_ledger:
        # No branch passed: record isolated failure observation without touching verified banks
        if failure_signatures:
            ledger.record_observation(
                scope,
                f"branch-fail:{search_id}",
                {"search_id": search_id, "task": task[:200], "error_signatures": list(dict.fromkeys(failure_signatures))[:8]},
                label=f"branch search {search_id} failed ({failure_signatures[0][:100]})",
                actor=actor,
            )

    record = {
        "id": search_id,
        "scope": scope,
        "task": task,
        "stages_plan": list(stage_plan),
        "prefix_sha256": prefix_sha256,
        "ok": bool(best_passing is not None and (commit_result["ok"] if commit_result else True)),
        "winner": {
            "branch_id": best_passing["branch_id"],
            "stage": best_passing["stage"],
            "score": best_passing["score"],
            "summary": best_passing["summary"],
            "files": best_passing["files"],
        } if best_passing else None,
        "extracted_repairs": extracted_repairs,
        "commit": commit_result,
        "stages": stages_log,
        "created_at": now(),
    }
    p = _search_path(search_id)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return record


def list_searches(limit=20, scope=None):
    d = branches_dir()
    names = sorted((n for n in os.listdir(d) if n.endswith(".json")), reverse=True)
    out = []
    for n in names:
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if scope and rec.get("scope") != scope:
            continue
        out.append({k: rec.get(k) for k in ("id", "scope", "task", "stages_plan", "prefix_sha256",
                                            "ok", "winner", "created_at")})
        if len(out) >= max(1, int(limit)):
            break
    return out


def get_search(search_id):
    p = _search_path(search_id)
    if not os.path.isfile(p):
        raise LookupError(f"branch search {search_id!r} not found")
    with open(p, encoding="utf-8") as f:
        return json.load(f)
