"""Switchboard-native deterministic spawner (`sb spawn`) and quota-governed N-task sweep engine (`sb sweep`).

At the exact instant of spawn, leases the highest-headroom healthy account across single- or
multi-provider pools via `quota.GOVERNOR`, launches a real Switchboard-managed interactive pane or
ephemeral headless worker process, auto-releases leases on exit, catches HTTP 429 per task to spill
onto healthy sibling accounts without failing the sweep, skips verified checkpoints on resume, and
writes atomic per-task receipts (`<out>.receipt.json`).
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid

from . import collar, discovery, nodes, provider_ban, quota, terminals
from .store import STATE, now

RATE_LIMIT_RX = re.compile(
    r"(?:\bhttp(?:/\d(?:\.\d)?)?|\bstatus(?:[_ ]?code)?|\bcode|\bapi[_ ]?error|\berror)\s*[:=(]?\s*429\b|"
    r"\b429\s+(?:too many requests|resource_exhausted|rate[ _-]?limit)|"
    r"RESOURCE_EXHAUSTED|rate[ _-]?limit|too many requests|quota exceeded|quota ran out|overloaded_error",
    re.I,
)
AGY_ARGV_PROMPT_MAX_BYTES = 64 * 1024  # Linux MAX_ARG_STRLEN is 128 KiB; stream larger agy prompts on stdin
MAX_RETAINED_FINISHED_SWEEPS = 16  # fallback cap if on-disk sweep save fails; persisted sweeps evict immediately
AUTH_EXPIRED_RX = re.compile(
    r"failed to authenticate|this login reached its time limit|oauth[^\n]*expired|token[^\n]*expired|"
    r"authentication[_ ]error|invalid[_ ]grant|not logged in|please log in|re-?authenticate|"
    r"unauthorized|\bhttp 401\b",
    re.I,
)
SPILLABLE_REFUSAL_RX = re.compile(
    r"cyber_policy|flagged for possible cybersecurity risk",
    re.I,
)
AUTH_QUARANTINE_S = 1800  # 30m quarantine on expired OAuth/auth so spawns & sweeps spill cleanly to healthy accounts
DEFAULT_MODELS = {
    "antigravity": "gemini-4-neon-high",
    "codex": "gpt-6.3-astra",
}
SEMANTIC_FAILURE_STATUSES = frozenset({
    "LOGIC_BREAK", "FAILED", "ERROR", "BLOCKED", "REFUSED", "AUTH_BLOCK", "PARTIAL",
})
_JSON_FENCE_RX = re.compile(r"```(?:json)?\s*\r?\n(.*?)```", re.I | re.S)
_HEADLESS_SB_CMD_RX = re.compile(
    r"\bsb\s+(?:queue(?:\s+(?:add|claim|start|done|fail|retry|set|release|pause|resume|cancel))?|run\b)",
    re.I,
)
_HEADLESS_SB_NEG_RX = re.compile(
    r"\b(?:do\s+not|don't|dont|never|cannot|can't|cant|without|avoid|no)\s+(?:\w+\s+){0,3}sb\s+(?:queue|run)\b",
    re.I,
)


def extract_structured_json(text):
    """Extract a top-level JSON object from CLI stdout (unwrapping optional markdown ```json fences)."""
    raw = (text or "").strip()
    if not raw:
        return None
    # 1. Direct JSON object
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    # 2. Markdown fenced JSON blocks (prefer last valid JSON dict block)
    fenced = _JSON_FENCE_RX.findall(raw)
    for block in reversed(fenced):
        cand = block.strip()
        if not cand.startswith("{"):
            continue
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    # 3. Trailing raw JSON object embedded after prose (scan last top-level '{' -> '}')
    end_idx = raw.rfind("}")
    if end_idx > 0:
        dec = json.JSONDecoder()
        pos = 0
        last_obj = None
        while True:
            start_idx = raw.find("{", pos, end_idx)
            if start_idx < 0:
                break
            try:
                obj, _ = dec.raw_decode(raw, start_idx)
                if isinstance(obj, dict):
                    last_obj = obj
            except ValueError:
                pass
            pos = start_idx + 1
        if last_obj is not None:
            return last_obj
    return None


def _is_truthy_break(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, dict)):
        return len(val) > 0
    return bool(val)


def inspect_semantic_output(text):
    """Distinguish transport exit_code==0 from semantic failure reported in structured JSON output.

    Returns {ok, status, semantic_status, error, parsed}. Fails closed (ok=False) whenever structured JSON
    output reports top-level status in SEMANTIC_FAILURE_STATUSES, ok is False, or non-empty hard_logic_break.
    """
    parsed = extract_structured_json(text)
    if isinstance(parsed, dict):
        raw_status = parsed.get("status")
        norm_status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
        status_fail = norm_status in SEMANTIC_FAILURE_STATUSES
        hlb = parsed.get("hard_logic_break")
        has_hlb = _is_truthy_break(hlb)
        ok_false = parsed.get("ok") is False
        if status_fail or has_hlb or ok_false:
            if status_fail:
                sem_st = norm_status.lower()
            elif has_hlb:
                sem_st = "logic_break"
            else:
                sem_st = "failed"
            reason = ""
            for k in ("hard_logic_break", "error", "reason", "message"):
                v = parsed.get(k)
                if isinstance(v, str) and v.strip():
                    reason = v.strip()
                    break
                if isinstance(v, (list, dict)) and v:
                    reason = json.dumps(v, ensure_ascii=False)[:300]
                    break
            if not reason:
                reason = f"semantic failure in structured output (status={raw_status!r}, ok={parsed.get('ok')!r})"
            return {
                "ok": False,
                "status": sem_st,
                "semantic_status": norm_status or sem_st.upper(),
                "error": _clip_error(reason, 400),
                "parsed": parsed,
            }
        return {
            "ok": True,
            "status": "done",
            "semantic_status": norm_status or None,
            "error": None,
            "parsed": parsed,
        }
    return {"ok": True, "status": "done", "semantic_status": None, "error": None, "parsed": None}


def detect_headless_sb_mismatch(prompt):
    """Detect prompts instructing headless workers (which have SB_AGENT stripped) to run `sb queue` or `sb run`."""
    found = []
    seen = set()
    for line in str(prompt or "").splitlines():
        if _HEADLESS_SB_NEG_RX.search(line):
            continue
        for m in _HEADLESS_SB_CMD_RX.finditer(line):
            cmd = " ".join(m.group(0).lower().split()[:2])
            if cmd not in seen:
                seen.add(cmd)
                found.append(cmd)
    return found


def _check_headless_sb_guard(hub, tasks_info, *, actor="owner", allow_headless_sb_commands=False):
    """Warn/refuse when headless spawn/sweep prompts ask workers to run `sb queue`/`sb run` without hub identity."""
    hits = []
    for tid, ptxt in tasks_info:
        cmds = detect_headless_sb_mismatch(ptxt)
        if cmds:
            hits.append((tid, cmds))
    if not hits:
        return []
    sample = ", ".join(f"{tid} ({'/'.join(cmds)})" for tid, cmds in hits[:5])
    more = f" (+{len(hits) - 5} more)" if len(hits) > 5 else ""
    msg = (
        f"Headless spawner workers have no Switchboard agent identity (SB_AGENT is unset) and will fail with "
        f"SB_IDENTITY_REFUSED when calling sb queue/sb run: {sample}{more}. "
        f"Submit compute via the project lead's sb run/sb queue or spawn an interactive agent pane "
        f"(or pass allow_headless_sb_commands=true only for read-only/doc tasks)."
    )
    if hub is not None and getattr(hub, "s", None) is not None:
        try:
            hub.s.event(actor or "owner", "system", f"headless sb-identity guard: {msg[:300]}")
        except Exception:
            pass
    if not allow_headless_sb_commands:
        raise ValueError(msg)
    return [msg]


def resolve_cli_bin(provider, *, hub=None):
    """Resolve the real executable path for a non-banned provider CLI (`agy`, `codex`)."""
    provider_ban.check_provider(provider, hub, action="spawner.resolve_cli_bin")
    name = terminals.cli_bin(provider)
    hit = shutil.which(name)
    if hit:
        return hit
    local = os.path.expanduser(os.path.join("~/.local/bin", name))
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    raise FileNotFoundError(f"CLI binary {name!r} for provider {provider!r} not found in PATH")


def sweeps_dir():
    base = os.path.join(os.path.expanduser(os.environ.get("SB_STATE", STATE)), "sweeps")
    os.makedirs(base, mode=0o700, exist_ok=True)
    return base


def _atomic_write_bytes(path, data, mode=0o644):
    full = os.path.abspath(os.path.expanduser(path))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    tmp = f"{full}.sb-tmp-{os.getpid()}-{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, full)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return full


def receipt_path_for(out_path):
    return os.path.abspath(os.path.expanduser(out_path)) + ".receipt.json"


def valid_checkpoint(out_path):
    """Return existing receipt dict if `out_path` and its verified receipt already exist with matching sha256
    AND the output payload itself does not report a semantic failure (LOGIC_BREAK/FAILED/etc.)."""
    if not out_path:
        return None
    full = os.path.abspath(os.path.expanduser(out_path))
    rp = receipt_path_for(full)
    if not (os.path.isfile(full) and os.path.isfile(rp)):
        return None
    try:
        with open(full, "rb") as f:
            raw = f.read()
        if not raw:
            return None
        with open(rp, "r", encoding="utf-8") as f:
            rec = json.load(f)
        if not (rec.get("ok") and rec.get("out_sha256") == hashlib.sha256(raw).hexdigest()):
            return None
        sem = inspect_semantic_output(raw.decode("utf-8", errors="replace"))
        if not sem["ok"]:
            return None
        return rec
    except (OSError, ValueError):
        return None
    return None


def _pick_model(provider, model=None, models=None):
    if isinstance(models, dict) and models.get(provider):
        return models[provider]
    if model:
        # Honor caller's model when compatible with chosen provider (or single-provider request)
        low = str(model).lower()
        if provider == "antigravity" and any(k in low for k in ("gemini", "neon", "argon", "carbon", "hydrogen", "orchestrator", "flash")):
            return model
        if provider == "codex" and (low.startswith(("gpt-", "o1", "o3", "o4")) or any(k in low for k in ("astra", "terra", "sol"))):
            return model
        if provider == "claude" and any(k in low for k in ("claude", "opus", "sonnet", "haiku", "fable")):
            return model
    return DEFAULT_MODELS.get(provider)


def _extract_agy_stream_json(out_txt, err_txt):
    """Extract final response, error, and status from `agy --output-format stream-json` NDJSON."""
    last_result = None
    deltas = []
    for line in (out_txt or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        et = ev.get("event")
        if et == "result" and isinstance(ev.get("result"), dict):
            last_result = ev["result"]
        elif et == "step_update" and isinstance(ev.get("step_update"), dict):
            su = ev["step_update"]
            if su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str):
                deltas.append(su["text_delta"])
    if last_result is not None:
        resp = last_result.get("response")
        res_err = last_result.get("error")
        if res_err and str(res_err) not in (err_txt or ""):
            err_txt = ((err_txt or "").rstrip("\n") + "\n" + str(res_err)).lstrip("\n")
        if resp is not None:
            return str(resp), err_txt, last_result.get("status")
    if deltas:
        return "".join(deltas), err_txt, None
    return out_txt, err_txt, None


def _exec_cli_task(provider, account, prompt, *, cwd=None, model=None, timeout_s=600, cancel_ev=None, hub=None):
    """Run one real headless provider CLI subprocess in its own process group, cleanly reaped on exit/timeout/cancel.
    Returns (exit_code, stdout_text, stderr_text)."""
    provider_ban.check_provider(provider, hub, model=model, action="spawner._exec_cli_task")
    env = discovery.account_env(account, provider)
    for k in list(env):
        if k.startswith(("TMUX", "CLAUDE_CODE_", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")):
            env.pop(k, None)
    for k in ("SB_AGENT", "SB_TURN", "SB_HOP"):
        env.pop(k, None)
    env["SB_SUBAGENT_LOCK"] = "1"
    env.update(terminals.AGENT_THREAD_DEFAULTS)
    env.setdefault("SB_HUB", terminals.hub_url())
    work_dir = cwd if (cwd and os.path.isdir(cwd)) else tempfile.gettempdir()
    codex_out_file = None
    stdin_text = None
    stdin_fp = None
    stdout_fp = None
    stderr_fp = None
    proc = None
    agy_stream_json = False
    timed_out = False
    cancelled = False
    out, err = "", ""

    try:
        if provider == "antigravity":
            from . import antigravity
            exe = resolve_cli_bin("antigravity")
            if len(prompt.encode("utf-8")) > AGY_ARGV_PROMPT_MAX_BYTES:
                agy_stream_json = True
                argv = [exe, "--dangerously-skip-permissions", "--input-format", "stream-json",
                        "--output-format", "stream-json"]
                if model:
                    argv += ["--model", antigravity.model_arg(model, exe)]
                stdin_text = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
            else:
                argv = [exe, "--dangerously-skip-permissions", "--output-format", "text"]
                if model:
                    argv += ["--model", antigravity.model_arg(model, exe)]
                argv += ["--print", prompt]
        elif provider == "codex":
            exe = resolve_cli_bin("codex")
            fd, codex_out_file = tempfile.mkstemp(prefix="sb-codex-out-", suffix=".txt")
            os.close(fd)
            argv = [exe, "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
                    "-c", "check_for_update_on_startup=false", "-o", codex_out_file]
            if model:
                argv += ["--model", model]
            argv.append("-")
            stdin_text = prompt
        elif provider == "claude":
            provider_ban.check_provider("claude", hub, model=model, action="spawner._exec_cli_task")
            exe = resolve_cli_bin("claude", hub=hub)
            argv = [exe, "-p", "--dangerously-skip-permissions", "--output-format", "text"]
            if model:
                argv += ["--model", model]
            stdin_text = prompt
        else:
            raise ValueError(f"unsupported provider {provider!r} for headless spawn")

        if stdin_text is not None:
            stdin_fp = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
            stdin_fp.write(stdin_text)
            stdin_fp.flush()
            stdin_fp.seek(0)

        # Redirect stdout & stderr to unlinked temp files instead of 64 KiB OS pipes so verbose CLIs
        # (e.g. `codex exec` streaming >64 KiB transcripts) never deadlock while polling for timeout/cancel.
        stdout_fp = tempfile.TemporaryFile(mode="w+b")
        stderr_fp = tempfile.TemporaryFile(mode="w+b")

        proc = subprocess.Popen(
            argv, stdin=(stdin_fp if stdin_fp is not None else subprocess.DEVNULL),
            stdout=stdout_fp, stderr=stderr_fp,
            cwd=work_dir, env=env, start_new_session=True,
        )
        deadline = time.monotonic() + max(10, int(timeout_s or 600))
        while proc.poll() is None:
            if cancel_ev is not None and cancel_ev.is_set():
                cancelled = True
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.25)
        if timed_out or cancelled:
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
            if fp is not None:
                try:
                    fp.close()
                except OSError:
                    pass
        if codex_out_file:
            if proc is not None:
                try:
                    if os.path.isfile(codex_out_file) and os.path.getsize(codex_out_file) > 0:
                        with open(codex_out_file, "r", encoding="utf-8", errors="replace") as cf:
                            codex_txt = cf.read()
                        if codex_txt.strip():
                            out = codex_txt
                except OSError:
                    pass
            try:
                os.unlink(codex_out_file)
            except OSError:
                pass

    if cancelled:
        return -15, out or "", (err or "") + "\ncancelled"
    if timed_out:
        return -9, out or "", (err or "") + f"\ntimed out after {timeout_s}s"
    if agy_stream_json:
        out, err, stream_status = _extract_agy_stream_json(out, err)
        if proc.returncode == 0 and stream_status and stream_status != "SUCCESS":
            return 1, out or "", (err or f"agy stream-json status={stream_status}")
    return proc.returncode, out or "", err or ""


def _clip_error(text, limit=400):
    """Clip CLI error text while preserving the tail so long startup banners never hide the real failure reason."""
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    head = max(40, limit // 4)
    tail = max(40, limit - head - 5)
    return s[:head].rstrip() + " ... " + s[-tail:].lstrip()


def run_ephemeral_task(hub, task, *, governor=None, runner_fn=None, cancel_ev=None,
                       default_providers=("antigravity",), default_model=None, default_models=None,
                       default_cwd=None, default_timeout_s=600, max_per_account=quota.DEFAULT_MAX_PER_ACCOUNT,
                       max_retries=4, exclude=None, holder="sb-spawn", sweep_id=None,
                       usage_override=None, accounts_override=None):
    """Execute one ephemeral Switchboard-managed worker with live quota leasing, 429/auth-expired spill, and atomic receipt."""
    gov = governor or quota.GOVERNOR
    exec_fn = runner_fn or _exec_cli_task
    tid = str(task.get("id") or f"task-{uuid.uuid4().hex[:8]}")
    provider_ban.check_providers(
        task.get("providers") or default_providers,
        hub,
        provider=task.get("provider"),
        model=task.get("model") or default_model,
        models=task.get("models") or default_models,
        action=f"ephemeral task {tid}",
    )
    out_path = task.get("out")
    if out_path:
        prev = valid_checkpoint(out_path)
        if prev:
            return {**prev, "task_id": tid, "status": "skipped_checkpoint"}

    prompt = task.get("prompt")
    if not prompt and task.get("prompt_file"):
        prompt = open(os.path.expanduser(task["prompt_file"]), "r", encoding="utf-8").read()
    if not prompt or not str(prompt).strip():
        raise ValueError(f"task {tid}: prompt or prompt_file is required")

    provs = quota.parse_providers(
        providers=task.get("providers") or default_providers,
        provider=task.get("provider"),
        hub=hub, reject_banned=True, action=f"ephemeral task {tid}",
    )
    cwd = task.get("cwd") or default_cwd
    timeout_s = int(task.get("timeout_s") or default_timeout_s or 600)
    retries = max(1, min(int(max_retries or 4), 10))
    base_exclude = [str(x).strip() for x in (list(exclude or []) + list(task.get("exclude") or [])) if str(x).strip()]
    rate_limited = []
    auth_failed = []
    refused_providers = []
    attempts = 0
    t0 = time.monotonic()
    last_err = ""
    chosen_acct = None
    chosen_prov = None
    chosen_model = None
    exit_code = -1

    while attempts < retries:
        if cancel_ev is not None and cancel_ev.is_set():
            last_err = "cancelled"
            break
        eligible_provs = [p for p in provs if p not in refused_providers]
        if not eligible_provs:
            break
        lres = gov.lease(
            hub, providers=eligible_provs, count=1, max_per_account=max_per_account,
            ttl_s=min(quota.MAX_LEASE_TTL_S, timeout_s + 120),
            exclude=base_exclude + rate_limited + auth_failed, holder=holder,
            usage_override=usage_override, accounts_override=accounts_override,
        )
        if not lres.get("ok"):
            if lres["action"] == "WAIT_SLOTS" and (cancel_ev is None or not cancel_ev.is_set()):
                gov.wait_for_slot(timeout_s=0.5)
                continue
            last_err = f"{lres['action']}: {lres['guidance']}"
            return {
                "sweep_id": sweep_id, "task_id": tid, "ok": False, "status": lres["action"].lower(),
                "account": chosen_acct, "provider": chosen_prov, "model": chosen_model,
                "exit_code": exit_code, "out_path": out_path, "out_sha256": None, "bytes": 0,
                "duration_s": round(time.monotonic() - t0, 2), "attempts": attempts,
                "rate_limited_accounts": rate_limited, "auth_failed_accounts": auth_failed,
                "refused_providers": refused_providers,
                "backoff_seconds": lres.get("backoff_seconds", 0),
                "error": last_err, "ts": now(),
            }

        lease = lres["leases"][0]
        lid = lease["lease_id"]
        chosen_acct = lease["account"]
        chosen_prov = lease["provider"]
        chosen_model = _pick_model(chosen_prov, task.get("model") or default_model, task.get("models") or default_models)
        attempts += 1
        quarantined = False
        try:
            exit_code, stdout_txt, stderr_txt = exec_fn(
                chosen_prov, chosen_acct, str(prompt),
                cwd=cwd, model=chosen_model, timeout_s=timeout_s, cancel_ev=cancel_ev,
            )
            combined_err = (stderr_txt or "") + "\n" + (stdout_txt if exit_code != 0 else "")
            if exit_code != 0 and RATE_LIMIT_RX.search(combined_err):
                quarantined = True
                rate_limited.append(chosen_acct)
                gov.report_429(
                    hub, account=chosen_acct, lease_id=lid, providers=eligible_provs,
                    reason=f"task {tid}: HTTP 429 / rate limit",
                    usage_override=usage_override, accounts_override=accounts_override,
                )
                last_err = f"429 on {chosen_acct}: {_clip_error(combined_err, 240)}"
                continue
            if exit_code != 0 and AUTH_EXPIRED_RX.search(combined_err):
                quarantined = True
                auth_failed.append(chosen_acct)
                gov.report_429(
                    hub, account=chosen_acct, lease_id=lid, providers=eligible_provs,
                    retry_after_s=AUTH_QUARANTINE_S,
                    reason=f"task {tid}: auth/OAuth expired — needs re-login",
                    usage_override=usage_override, accounts_override=accounts_override,
                )
                last_err = f"auth expired on {chosen_acct}: {_clip_error(combined_err, 240)}"
                continue
            if exit_code != 0 and SPILLABLE_REFUSAL_RX.search(combined_err):
                if chosen_prov not in refused_providers:
                    refused_providers.append(chosen_prov)
                last_err = f"policy refusal on {chosen_prov} ({chosen_acct}): {_clip_error(combined_err, 240)}"
                if any(p not in refused_providers for p in provs):
                    continue
                break
            if exit_code == 0 and stdout_txt is not None:
                data = stdout_txt.encode("utf-8")
                sha = hashlib.sha256(data).hexdigest()
                written_path = None
                if out_path:
                    written_path = _atomic_write_bytes(out_path, data)
                sem = inspect_semantic_output(stdout_txt)
                rec = {
                    "sweep_id": sweep_id, "task_id": tid,
                    "ok": bool(sem["ok"]),
                    "status": sem["status"],
                    "semantic_status": sem["semantic_status"],
                    "account": chosen_acct, "provider": chosen_prov, "model": chosen_model,
                    "exit_code": 0, "out_path": written_path, "out_sha256": sha, "bytes": len(data),
                    "duration_s": round(time.monotonic() - t0, 2), "attempts": attempts,
                    "rate_limited_accounts": rate_limited, "auth_failed_accounts": auth_failed,
                    "refused_providers": refused_providers,
                    "error": sem["error"], "ts": now(),
                }
                if written_path:
                    _atomic_write_bytes(receipt_path_for(written_path), json.dumps(rec, indent=2).encode("utf-8"))
                return rec
            last_err = _clip_error(stderr_txt or stdout_txt or f"exit {exit_code}", 400)
            break
        finally:
            if not quarantined:
                gov.release(lid)

    rec = {
        "sweep_id": sweep_id, "task_id": tid, "ok": False, "status": "failed",
        "account": chosen_acct, "provider": chosen_prov, "model": chosen_model,
        "exit_code": exit_code, "out_path": out_path, "out_sha256": None, "bytes": 0,
        "duration_s": round(time.monotonic() - t0, 2), "attempts": attempts,
        "rate_limited_accounts": rate_limited, "auth_failed_accounts": auth_failed,
        "refused_providers": refused_providers,
        "error": last_err or "failed", "ts": now(),
    }
    if out_path:
        try:
            _atomic_write_bytes(receipt_path_for(out_path), json.dumps(rec, indent=2).encode("utf-8"))
        except OSError:
            pass
    return rec


def spawn_agent(hub, b, *, actor="owner", governor=None, runner_fn=None,
                usage_override=None, accounts_override=None):
    """Deterministic single spawn (`sb spawn`): leases highest-headroom account across pool and either:
    - launches a real Switchboard-managed interactive agent pane (default), or
    - runs an ephemeral headless process writing atomic output + receipt (when `out` is specified)."""
    gov = governor or quota.GOVERNOR
    provider_ban.check_providers(
        b.get("providers"),
        hub,
        provider=b.get("provider"),
        model=b.get("model"),
        models=b.get("models"),
        action="sb spawn",
    )
    collar.check_egress(
        hub, actor, "spawn",
        byte_len=len(str(b.get("task") or b.get("prompt") or b.get("title") or "").encode("utf-8")),
    )
    pid = hub.context_scope(actor, b.get("project"))
    provs = quota.parse_providers(
        providers=b.get("providers"), provider=b.get("provider") or "antigravity",
        hub=hub, reject_banned=True, action="sb spawn",
    )
    max_per = int(b.get("max_per_account") or quota.DEFAULT_MAX_PER_ACCOUNT)
    excl = b.get("exclude") or []

    # One-shot ephemeral headless worker mode when `out` is given (auto-collapses cleanly on exit)
    if b.get("out"):
        ep_tid = b.get("title") or f"spawn-{uuid.uuid4().hex[:6]}"
        ep_prompt = b.get("task") or b.get("prompt")
        if not ep_prompt and b.get("prompt_file"):
            try:
                with open(os.path.expanduser(b["prompt_file"]), "r", encoding="utf-8") as pf:
                    ep_prompt = pf.read()
            except OSError:
                ep_prompt = ""
        warnings = _check_headless_sb_guard(
            hub, [(ep_tid, ep_prompt or "")],
            actor=actor or "owner",
            allow_headless_sb_commands=bool(b.get("allow_headless_sb_commands")),
        )
        rec = run_ephemeral_task(
            hub,
            {"id": ep_tid,
             "prompt": b.get("task") or b.get("prompt"),
             "prompt_file": b.get("prompt_file"),
             "out": b["out"], "cwd": b.get("cwd"), "model": b.get("model"),
             "models": b.get("models"), "providers": provs,
             "timeout_s": b.get("timeout_s") or 600},
            governor=gov, runner_fn=runner_fn, default_providers=provs,
            max_per_account=max_per, max_retries=int(b.get("retries") or 4),
            exclude=excl, holder=actor or "owner",
            usage_override=usage_override, accounts_override=accounts_override,
        )
        out_dict = {"ok": rec["ok"], "mode": "ephemeral", "project": pid, "receipt": rec}
        if warnings:
            out_dict["warnings"] = warnings
        return out_dict

    # Persistent interactive Switchboard agent pane mode
    lres = gov.lease(
        hub, providers=provs, count=1, max_per_account=max_per, ttl_s=120,
        exclude=excl, holder=actor or "owner",
        usage_override=usage_override, accounts_override=accounts_override,
    )
    if not lres.get("ok"):
        return {
            "ok": False, "mode": "agent", "project": pid,
            "action": lres["action"], "backoff_seconds": lres.get("backoff_seconds", 0),
            "guidance": lres.get("guidance"),
        }
    lease = lres["leases"][0]
    lid = lease["lease_id"]
    chosen_acct = lease["account"]
    chosen_prov = lease["provider"]
    chosen_model = _pick_model(chosen_prov, b.get("model"), b.get("models"))
    try:
        view = hub.create_agent({
            "project": pid,
            "provider": chosen_prov,
            "account": chosen_acct,
            "model": chosen_model,
            "effort": b.get("effort"),
            "cwd": b.get("cwd"),
            "title": b.get("title") or f"spawn-{pid}",
            "permission_mode": b.get("permission_mode") or "auto",
            "prompt": b.get("task") or b.get("prompt"),
            "idem": b.get("idem"),
            "from": actor or "owner",
        })
        if b.get("blind") and hasattr(hub, "set_blind"):
            hub.set_blind(view["id"], True)
            view = hub.agent_view(hub.s.agent(view["id"]))
        hub.s.event(view["id"], "system",
                    f"spawned via sb spawn on {chosen_acct} ({chosen_prov}, min_left={lease['bottleneck_left_pct']}%)")
        return {
            "ok": True,
            "mode": "agent",
            "project": pid,
            "agent": view,
            "chosen_account": chosen_acct,
            "chosen_provider": chosen_prov,
            "chosen_model": chosen_model,
            "bottleneck_left_pct": lease["bottleneck_left_pct"],
            "blind": bool(b.get("blind")),
        }
    finally:
        gov.release(lid)


class SweepManager:
    """In-hub background N-task fan-out manager enforcing per-account caps, 429 spill, and checkpoint resume."""

    def __init__(self, governor=None):
        self._gov = governor or quota.GOVERNOR
        self._lock = threading.Lock()
        self._sweeps = {}  # sweep_id -> state dict (with _cancel Event)

    def _save(self, sw):
        snap = self._public(sw)
        try:
            _atomic_write_bytes(os.path.join(sweeps_dir(), f"{sw['id']}.json"),
                                json.dumps(snap, indent=2).encode("utf-8"), mode=0o600)
            return True
        except OSError:
            return False

    def _evict_finished(self, sid=None, saved=False):
        """Drop finished sweep payloads from hub RAM once persisted to disk (caller holds self._lock)."""
        if sid and saved:
            self._sweeps.pop(sid, None)
            return
        if sid and sid in self._sweeps:
            for t in self._sweeps[sid].get("tasks") or ():
                t.pop("prompt", None)
        finished = [k for k, v in self._sweeps.items() if v.get("state") != "running"]
        while len(finished) > MAX_RETAINED_FINISHED_SWEEPS:
            self._sweeps.pop(finished.pop(0), None)

    def _public(self, sw):
        counts = {"pending": 0, "running": 0, "done": 0, "skipped_checkpoint": 0, "failed": 0, "cancelled": 0}
        by_acct = {}
        for t in sw["tasks"]:
            st = t.get("status") or "pending"
            counts[st] = counts.get(st, 0) + 1
            acct = t.get("account")
            if acct:
                by_acct[acct] = by_acct.get(acct, 0) + 1
        return {
            "id": sw["id"],
            "project": sw["project"],
            "created_by": sw["created_by"],
            "state": sw["state"],
            "providers": sw["providers"],
            "max_per_account": sw["max_per_account"],
            "max_concurrency": sw["max_concurrency"],
            "blind": sw["blind"],
            "warnings": list(sw.get("warnings") or ()),
            "total": len(sw["tasks"]),
            "counts": counts,
            "by_account": by_acct,
            "created_at": sw["created_at"],
            "finished_at": sw["finished_at"],
            "tasks": [dict(t) for t in sw["tasks"]],
        }

    def start(self, hub, b, *, actor="owner", runner_fn=None, usage_override=None, accounts_override=None):
        provider_ban.check_providers(
            b.get("providers"),
            hub,
            provider=b.get("provider"),
            model=b.get("model"),
            models=b.get("models"),
            action="sb sweep",
        )
        collar.check_egress(
            hub, actor, "sweep",
            byte_len=len(json.dumps(b, default=str).encode("utf-8")),
        )
        pid = hub.context_scope(actor, b.get("project"))
        raw_tasks = b.get("tasks")
        if not raw_tasks and b.get("manifest"):
            raw_tasks = load_manifest(b["manifest"])
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ValueError("tasks (non-empty list) or manifest path is required")
        if len(raw_tasks) > 500:
            raise ValueError("at most 500 tasks per sweep")

        provs = list(quota.parse_providers(
            providers=b.get("providers"), provider=b.get("provider") or "antigravity",
            hub=hub, reject_banned=True, action="sb sweep",
        ) or provider_ban.filter_allowed(quota.POOL_PROVIDERS, hub))
        max_per = max(1, min(int(b.get("max_per_account") or quota.DEFAULT_MAX_PER_ACCOUNT), quota.MAX_MAX_PER_ACCOUNT))
        max_conc = max(1, min(int(b.get("max_concurrency") or (max_per * 4)), 32))
        timeout_s = max(10, min(int(b.get("timeout_s") or 600), 7200))
        retries = max(1, min(int(b.get("retries") or 4), 10))
        out_dir = b.get("out_dir")
        sid = f"sweep-{time.strftime('%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"

        norm_tasks = []
        guard_prompts = []
        for idx, t in enumerate(raw_tasks):
            if not isinstance(t, dict):
                raise ValueError(f"task #{idx} must be a JSON object")
            tid = str(t.get("id") or f"t{idx + 1:03d}")
            provider_ban.check_providers(
                t.get("providers"),
                hub,
                provider=t.get("provider"),
                model=t.get("model"),
                models=t.get("models"),
                action=f"sb sweep task {tid}",
            )
            out_p = t.get("out") or (os.path.join(out_dir, f"{tid}.out.txt") if out_dir else None)
            ptxt = t.get("prompt")
            if not ptxt and t.get("prompt_file"):
                try:
                    with open(os.path.expanduser(t["prompt_file"]), "r", encoding="utf-8") as pf:
                        ptxt = pf.read()
                except OSError:
                    ptxt = ""
            guard_prompts.append((tid, ptxt or ""))
            norm_tasks.append({
                "id": tid,
                "prompt": t.get("prompt"),
                "prompt_file": t.get("prompt_file"),
                "out": out_p,
                "cwd": t.get("cwd") or b.get("cwd"),
                "model": t.get("model") or b.get("model"),
                "models": t.get("models") or b.get("models"),
                "providers": t.get("providers") or provs,
                "timeout_s": int(t.get("timeout_s") or timeout_s),
                "status": "pending",
                "account": None,
                "provider": None,
                "exit_code": None,
                "out_sha256": None,
                "error": None,
            })
        warnings = _check_headless_sb_guard(
            hub, guard_prompts,
            actor=actor or "owner",
            allow_headless_sb_commands=bool(b.get("allow_headless_sb_commands")),
        )

        cancel_ev = threading.Event()
        sw = {
            "id": sid,
            "project": pid,
            "created_by": actor or "owner",
            "state": "running",
            "providers": provs,
            "max_per_account": max_per,
            "max_concurrency": max_conc,
            "retries": retries,
            "blind": bool(b.get("blind")),
            "warnings": warnings,
            "created_at": now(),
            "finished_at": None,
            "tasks": norm_tasks,
            "_cancel": cancel_ev,
        }
        with self._lock:
            self._sweeps[sid] = sw
            self._save(sw)

        def drive():
            try:
                sem = threading.Semaphore(max_conc)
                workers = []
                # First pass: immediately resolve verified checkpoints
                pending_idxs = []
                for i, t in enumerate(sw["tasks"]):
                    prev = valid_checkpoint(t.get("out"))
                    if prev:
                        with self._lock:
                            t.update(status="skipped_checkpoint", account=prev.get("account"),
                                     provider=prev.get("provider"), exit_code=0,
                                     out_sha256=prev.get("out_sha256"), error=None)
                    else:
                        pending_idxs.append(i)
                with self._lock:
                    self._save(sw)

                def run_one(idx):
                    t = sw["tasks"][idx]
                    try:
                        if cancel_ev.is_set():
                            with self._lock:
                                t["status"] = "cancelled"
                            return
                        with self._lock:
                            t["status"] = "running"
                        rec = run_ephemeral_task(
                            hub, t, governor=self._gov, runner_fn=runner_fn, cancel_ev=cancel_ev,
                            default_providers=provs, default_model=b.get("model"), default_models=b.get("models"),
                            default_cwd=b.get("cwd"), default_timeout_s=timeout_s,
                            max_per_account=max_per, max_retries=retries,
                            exclude=b.get("exclude") or None,
                            holder=f"{sid}:{t['id']}", sweep_id=sid,
                            usage_override=usage_override, accounts_override=accounts_override,
                        )
                        with self._lock:
                            t.update(
                                status="cancelled" if cancel_ev.is_set() and not rec["ok"] else rec["status"],
                                account=rec.get("account"), provider=rec.get("provider"),
                                exit_code=rec.get("exit_code"), out_sha256=rec.get("out_sha256"),
                                error=rec.get("error"),
                            )
                            self._save(sw)
                    except Exception as exc:
                        with self._lock:
                            t.update(
                                status="cancelled" if cancel_ev.is_set() else "failed",
                                error=f"{type(exc).__name__}: {exc}"[:400],
                            )
                            self._save(sw)
                    finally:
                        sem.release()

                for idx in pending_idxs:
                    if cancel_ev.is_set():
                        with self._lock:
                            sw["tasks"][idx]["status"] = "cancelled"
                        continue
                    sem.acquire()
                    if cancel_ev.is_set():
                        sem.release()
                        with self._lock:
                            sw["tasks"][idx]["status"] = "cancelled"
                        continue
                    th = threading.Thread(target=run_one, args=(idx,), daemon=True)
                    workers.append(th)
                    th.start()
                for th in workers:
                    th.join()
            finally:
                with self._lock:
                    for t in sw["tasks"]:
                        if t["status"] in ("pending", "running"):
                            t["status"] = "cancelled" if cancel_ev.is_set() else "failed"
                            if not t.get("error"):
                                t["error"] = "cancelled" if cancel_ev.is_set() else "task terminated unexpectedly"
                    if cancel_ev.is_set():
                        sw["state"] = "cancelled"
                    elif all(t["status"] in ("done", "skipped_checkpoint") for t in sw["tasks"]):
                        sw["state"] = "done"
                    elif any(t["status"] == "pause_and_checkpoint" for t in sw["tasks"]) and not any(
                        t["status"] not in ("done", "skipped_checkpoint", "pause_and_checkpoint")
                        for t in sw["tasks"]
                    ):
                        sw["state"] = "paused_quota"
                    else:
                        sw["state"] = "completed_with_errors"
                    sw["finished_at"] = now()
                    saved = self._save(sw)
                    self._evict_finished(sid, saved=saved)

        threading.Thread(target=drive, daemon=True).start()
        with self._lock:
            return self._public(sw)

    def _reconcile_doc(self, doc, path=None, *, raise_on_write_error=False):
        """Transition an orphaned on-disk `state='running'` sweep (not in live `_sweeps`) to terminal state."""
        if not isinstance(doc, dict) or doc.get("state") != "running":
            return doc
        raw_tasks = doc.get("tasks") if isinstance(doc.get("tasks"), list) else []
        tasks = [t for t in raw_tasks if isinstance(t, dict)]
        for t in tasks:
            if t.get("status") not in ("pending", "running"):
                continue
            prev = valid_checkpoint(t.get("out"))
            if prev:
                t.update(
                    status="done",
                    account=prev.get("account") or t.get("account"),
                    provider=prev.get("provider") or t.get("provider"),
                    exit_code=0,
                    out_sha256=prev.get("out_sha256"),
                    error=None,
                )
            else:
                t["status"] = "interrupted"
                if not t.get("error"):
                    t["error"] = "interrupted by hub restart (sweep driver detached)"
        counts = {"pending": 0, "running": 0, "done": 0, "skipped_checkpoint": 0, "failed": 0, "cancelled": 0}
        by_acct = {}
        for t in tasks:
            st = t.get("status") or "pending"
            counts[st] = counts.get(st, 0) + 1
            acct = t.get("account")
            if acct:
                by_acct[acct] = by_acct.get(acct, 0) + 1
        doc["counts"] = counts
        doc["by_account"] = by_acct
        doc["state"] = "done" if tasks and all(t.get("status") in ("done", "skipped_checkpoint") for t in tasks) else "interrupted"
        doc["finished_at"] = doc.get("finished_at") or now()
        if path:
            try:
                _atomic_write_bytes(path, json.dumps(doc, indent=2).encode("utf-8"), mode=0o600)
            except OSError:
                if raise_on_write_error:
                    raise
        return doc

    def reconcile_orphaned(self):
        """Reconcile any on-disk sweeps still marked `running` that have no live driver in `_sweeps`."""
        fixed = []
        sdir = sweeps_dir()
        try:
            names = sorted(os.listdir(sdir))
        except OSError:
            return fixed
        for fn in names:
            if not fn.endswith(".json"):
                continue
            p = os.path.join(sdir, fn)
            with self._lock:
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                except (OSError, ValueError):
                    continue
                if not isinstance(doc, dict):
                    continue
                sid = doc.get("id")
                if doc.get("state") == "running" and sid and sid not in self._sweeps:
                    try:
                        self._reconcile_doc(doc, p, raise_on_write_error=True)
                    except OSError:
                        continue
                    fixed.append(sid)
        return fixed

    def get(self, sweep_id):
        p = os.path.join(sweeps_dir(), f"{sweep_id}.json")
        with self._lock:
            sw = self._sweeps.get(sweep_id)
            if sw:
                return self._public(sw)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                    if not isinstance(doc, dict):
                        raise ValueError("sweep document is not a JSON object")
                    if doc.get("state") == "running":
                        doc = self._reconcile_doc(doc, p)
                    return doc
                except (OSError, ValueError):
                    pass
        raise LookupError(f"sweep {sweep_id!r} not found")

    def list_sweeps(self, project=None, limit=30):
        out = {}
        sdir = sweeps_dir()
        for fn in sorted(os.listdir(sdir), reverse=True)[:limit * 2]:
            if not fn.endswith(".json"):
                continue
            p = os.path.join(sdir, fn)
            try:
                with self._lock:
                    with open(p, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                    if not isinstance(doc, dict):
                        continue
                    sid = doc.get("id")
                    if not sid:
                        continue
                    if doc.get("state") == "running" and sid not in self._sweeps:
                        doc = self._reconcile_doc(doc, p)
                if not project or doc.get("project") == project:
                    out[sid] = {k: v for k, v in doc.items() if k != "tasks"}
            except (OSError, ValueError):
                continue
        with self._lock:
            for sid, sw in self._sweeps.items():
                if not project or sw["project"] == project:
                    pub = self._public(sw)
                    out[sid] = {k: v for k, v in pub.items() if k != "tasks"}
        return sorted(out.values(), key=lambda x: x.get("created_at") or "", reverse=True)[:limit]

    def cancel(self, sweep_id):
        p = os.path.join(sweeps_dir(), f"{sweep_id}.json")
        with self._lock:
            sw = self._sweeps.get(sweep_id)
            if sw:
                sw["_cancel"].set()
                return self._public(sw)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                    if not isinstance(doc, dict):
                        raise ValueError("sweep document is not a JSON object")
                    if doc.get("state") == "running":
                        return self._reconcile_doc(doc, p)
                    return doc
                except (OSError, ValueError):
                    pass
        raise LookupError(f"active sweep {sweep_id!r} not found")

    def has_running(self, project=None):
        with self._lock:
            return any(
                sw["state"] == "running" and (project is None or sw["project"] == project)
                for sw in self._sweeps.values()
            )


def load_manifest(path):
    """Load a JSON array or JSONL file of sweep task dicts."""
    full = os.path.abspath(os.path.expanduser(path))
    raw = open(full, "r", encoding="utf-8").read().strip()
    if not raw:
        return []
    if raw.startswith("["):
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError("JSON manifest must be an array of task objects")
        return data
    if raw.startswith("{") and "\n" not in raw:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("tasks"), list):
            return obj["tasks"]
        return [obj]
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


SWEEPS = SweepManager()
