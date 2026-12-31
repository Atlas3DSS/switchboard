"""Deterministic compute-queue continuity, result/artifact archival, runaway guards, and sandboxed local-model fallback.

Designed for unattended runs and cloud-LLM quota exhaustion:
  1. Deterministic core (ALWAYS active, zero LLM needed):
     - Archives every finished/failed/stopped/preempted sb job BEFORE jobs.collect() removes its transient unit:
       persists the last 120 journal lines to $STATE/job_logs/<job_id>.log, hashes local output artifacts (SHA-256),
       and appends an immutable record to $STATE/results_ledger.jsonl + SQLite.
     - Optionally mirrors completed/failed tasks from an external SQLite queue (SB_EXTERNAL_QUEUE_DB, read-only)
       into the same durable ledger.
     - Enforces hard runaway & data-loss guards: host disk/inode emergency brake (pauses new chain launches before
       ENOSPC can corrupt partial outputs), over-runtime stopper (always saves log first), and zero-progress stall
       tracking (never stops adopted or protected jobs).
  2. Strictly sandboxed local-model fallback (ONLY when cloud quota is exhausted or mode=='on'):
     - Talks to a loopback OpenAI-compatible server (default 127.0.0.1:8003) in pure text JSON mode with ZERO tools,
       ZERO shell access, ZERO code editing, and ZERO ability to invent commands.
     - Python enforces a hard 5-action allowlist: noop | stop_runaway | retry_chain | resume_chain | page_owner.
       Any invalid JSON, unknown action, mismatched ID, or non-retryable error defaults safely to noop.
"""
import hashlib
import http.client
import json
import os
import re
import shlex
import sqlite3
import time
import urllib.parse

from . import accounts, chains, discovery, hosts, ingine, jobs
from .store import STATE, epoch, now, private_dir

DEFAULT_LOCAL_URLS = ("http://127.0.0.1:8003",)
G4_QUEUE_DB = os.environ.get("SB_EXTERNAL_QUEUE_DB") or None
STORAGE_CHECK_DIR = os.environ.get("SB_AUTOPILOT_STORAGE_DIR") or ""
ALLOWED_ACTIONS = frozenset({"noop", "stop_runaway", "retry_chain", "resume_chain", "page_owner"})
NON_RETRYABLE_RE = re.compile(
    r"SyntaxError|IndentationError|ModuleNotFoundError|ImportError|FileNotFoundError|PermissionError|"
    r"No space left on device|ENOSPC|CUDA out of memory|OutOfMemoryError|unrecognized arguments",
    re.I,
)
ARTIFACT_PATH_RE = re.compile(
    r"(/(?:mnt|home)/[A-Za-z0-9_./-]+\.(?:json|jsonl|csv|tsv|md|txt|pt|pth|safetensors|gguf|mp4|png|wav|parquet|log))\b"
)
HASH_MAX_BYTES = 64 * 1024 * 1024
KEEP_UNITS_RE = re.compile(r"(keeper|watchdog|server|daemon|web|lan|tunnel|activator|proxy)", re.I)
REMOTE_CHILD_RE = re.compile(r"^(ssh|scp|sftp|rsync|mosh-client|vastai|gcloud|kubectl|cloudflared)$", re.I)

DEFAULTS = {
    "mode": "auto",               # auto (local fallback when cloud quota exhausted) | on | off
    "archive": True,              # always archive job logs + SHA-256 artifact ledger before unit collection
    "credit_guard": "auto",       # auto (pause non-exempt agents when quota hits 100%/429) | on | off
    "credit_allowed_projects": ["switchboard"],
    "credit_allowed_agents": [],
    "local_url": None,            # optional override; defaults to http://127.0.0.1:8003
    "local_model": "local-model",
    "stall_min": 45,              # minutes of 0 CPU delta + <1% GPU util before local-model triage
    "hard_stall_min": 90,         # minutes of 0 CPU delta + <1% GPU util + unchanged log before hard stop
    "min_root_gib": 10.0,         # emergency disk brake for /
    "min_storage_gib": 50.0,      # emergency disk brake for SB_AUTOPILOT_STORAGE_DIR
    "min_storage_inodes": 40000,  # emergency inode brake for SB_AUTOPILOT_STORAGE_DIR
    "local_cooldown_s": 120,      # min seconds between local-model consultations
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_results (
  job_id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  chain_id INTEGER,
  name TEXT,
  project TEXT,
  agent TEXT,
  host TEXT,
  state TEXT,
  exit_code INTEGER,
  runtime_s INTEGER,
  log_path TEXT,
  artifacts_json TEXT DEFAULT '[]',
  summary TEXT,
  archived_at TEXT
);
CREATE INDEX IF NOT EXISTS job_results_archived ON job_results(archived_at DESC);
"""

LOCAL_SYSTEM_PROMPT = (
    "You are Switchboard's strictly bounded continuity supervisor. Cloud LLM quota is exhausted. "
    "You have NO tools, NO shell, NO ability to edit code, and NO ability to invent or modify commands. "
    "Your ONLY mandate is: keep pre-approved compute plans moving, stop confirmed runaways, and prevent data loss.\n"
    "Reply with ONE compact JSON object and nothing else:\n"
    '{"action": "noop|stop_runaway|retry_chain|resume_chain|page_owner", "target_id": "<exact id from input or null>", "reason": "<one plain sentence <= 160 chars>"}\n'
    "Rules:\n"
    "- Default to \"noop\" whenever anything is uncertain or a job may still be making progress.\n"
    "- Use \"stop_runaway\" ONLY for the exact suspected job_id when logs/metrics clearly show a wedged/infinite hang.\n"
    "- Use \"retry_chain\" ONLY for the exact failed chain_id when the failure looks transient (network/SSH/OOM race/timeout), NEVER for code/syntax/missing-file bugs.\n"
    "- Use \"resume_chain\" ONLY for the exact paused chain_id if its pause reason is cleared.\n"
    "- Use \"page_owner\" when human intervention is needed to avoid losing work or wasting hours."
)


def _state_root():
    return os.path.expanduser(os.environ.get("SB_STATE", STATE))


def logs_dir():
    d = os.path.join(_state_root(), "job_logs")
    private_dir(d)
    return d


def ledger_path():
    return os.path.join(_state_root(), "results_ledger.jsonl")


def audit_path():
    return os.path.join(_state_root(), "autopilot.jsonl")


def init(store):
    store.db.executescript(SCHEMA)


def settings(store):
    cfg = dict(DEFAULTS)
    cfg.update(store.setting("autopilot", {}) or {})
    return cfg


def set_settings(store, upd):
    cfg = {**settings(store), **{k: v for k, v in (upd or {}).items() if k in DEFAULTS}}
    if cfg["mode"] not in ("auto", "on", "off"):
        raise ValueError("autopilot.mode must be auto, on, or off")
    if cfg["credit_guard"] not in ("auto", "on", "off"):
        raise ValueError("autopilot.credit_guard must be auto, on, or off")
    for k in ("credit_allowed_projects", "credit_allowed_agents"):
        v = cfg.get(k)
        if isinstance(v, str):
            cfg[k] = [x.strip() for x in v.split(",") if x.strip()]
        elif isinstance(v, list):
            cfg[k] = [str(x).strip() for x in v if str(x).strip()]
        else:
            cfg[k] = list(DEFAULTS[k])
    cfg["archive"] = bool(cfg["archive"])
    cfg["stall_min"] = max(5, int(cfg["stall_min"]))
    cfg["hard_stall_min"] = max(cfg["stall_min"] + 10, int(cfg["hard_stall_min"]))
    cfg["min_root_gib"] = max(1.0, float(cfg["min_root_gib"]))
    cfg["min_storage_gib"] = max(5.0, float(cfg["min_storage_gib"]))
    cfg["min_storage_inodes"] = max(1000, int(cfg["min_storage_inodes"]))
    cfg["local_cooldown_s"] = max(15, int(cfg["local_cooldown_s"]))
    store.set_setting("autopilot", cfg)
    return cfg


def _append_jsonl(path, rec):
    private_dir(os.path.dirname(path))
    row = dict(rec)
    row.setdefault("ts", now())
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _is_box_path(path):
    blocked = [os.path.normpath(os.path.expanduser(p.strip()))
               for p in os.environ.get("SB_BLOCKED_ARTIFACT_PREFIXES", "").split(":") if p.strip()]
    if not blocked:
        return False
    norm = os.path.normpath(os.path.expanduser(path or ""))
    return any(norm == b or norm.startswith(b + "/") for b in blocked)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def collect_artifacts(texts, max_files=24):
    """Discover and fingerprint local output files referenced in argv/log tail (read-only, never touches Box)."""
    seen = set()
    out = []
    for txt in texts:
        for m in ARTIFACT_PATH_RE.finditer(txt or ""):
            p = m.group(1).rstrip(".,;:)")
            if p in seen or _is_box_path(p):
                continue
            seen.add(p)
            try:
                if not os.path.isfile(p):
                    continue
                real = os.path.realpath(p)
                if _is_box_path(real):
                    continue
                st = os.stat(real)
                item = {"path": p, "bytes": st.st_size, "mtime": int(st.st_mtime)}
                if 0 < st.st_size <= HASH_MAX_BYTES:
                    item["sha256"] = _sha256_file(real)
                out.append(item)
                if len(out) >= max_files:
                    return out
            except OSError:
                continue
    return out


def save_job_log(hub, job, lines=120, suffix=""):
    """Fetch last N journal lines for job from its host and save persistently under $STATE/job_logs/."""
    jid = job["id"]
    if not job.get("host") or not job.get("unit"):
        return None, ""
    text = ""
    try:
        h = hosts.host(hosts.load_config(), job["host"])
        rc, out, _ = hosts.run_on(
            h, f"journalctl --user -u {shlex.quote(job['unit'])} -n {int(lines)} --no-pager -o short-iso 2>/dev/null || true\n",
            timeout=25,
        )
        text = (out or "")[-40000:]
    except Exception:
        text = ""
    fname = f"{jid}{suffix}.log"
    p = os.path.join(logs_dir(), fname)
    try:
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(p, 0o600)
    except OSError:
        return None, text
    return p, text


def archive_job(hub, job):
    """Deterministically archive one finalized sb job (log tail + SHA-256 artifacts) into SQLite & results_ledger.jsonl."""
    init(hub.s)
    jid = job["id"]
    if hub.s.one("SELECT 1 n FROM job_results WHERE job_id=?", (jid,)):
        return None
    log_p, log_txt = save_job_log(hub, job, lines=120)
    argv_txt = " ".join(json.loads(job.get("argv") or "[]")) if isinstance(job.get("argv"), str) else " ".join(job.get("argv") or [])
    artifacts = collect_artifacts([argv_txt, log_txt])
    chain_row = hub.s.one("SELECT id FROM chain_tasks WHERE job_id=? ORDER BY id DESC LIMIT 1", (jid,))
    chain_id = chain_row["id"] if chain_row else None
    t0, t1 = epoch(job.get("started_at")), epoch(job.get("finished_at"))
    runtime_s = int(max(0, t1 - t0)) if (t0 and t1) else None
    last_lines = [l.strip() for l in log_txt.splitlines() if l.strip()][-3:]
    summary = (job.get("reason") or (" | ".join(last_lines)[-240:] if last_lines else job["state"]))[:300]
    ts = now()
    rec = {
        "job_id": jid,
        "source": "switchboard",
        "chain_id": chain_id,
        "name": job.get("name"),
        "project": job.get("project"),
        "agent": job.get("agent"),
        "host": job.get("host"),
        "state": job.get("state"),
        "exit_code": job.get("exit_code"),
        "runtime_s": runtime_s,
        "log_path": log_p,
        "artifacts": artifacts,
        "summary": summary,
        "archived_at": ts,
    }
    hub.s.x(
        """INSERT OR IGNORE INTO job_results(job_id,source,chain_id,name,project,agent,host,state,exit_code,
           runtime_s,log_path,artifacts_json,summary,archived_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (jid, "switchboard", chain_id, rec["name"], rec["project"], rec["agent"], rec["host"], rec["state"],
         rec["exit_code"], runtime_s, log_p, json.dumps(artifacts), summary, ts),
    )
    _append_jsonl(ledger_path(), rec)
    return rec


def archive_completed_jobs(hub, g4_db_path=G4_QUEUE_DB):
    """Archive all newly finalized non-adopted sb jobs (before unit cleanup) + mirror new G4 SQLite completions."""
    init(hub.s)
    if not settings(hub.s).get("archive", True):
        return []
    archived = []
    # 1. Finalized Switchboard jobs not yet in job_results (recent 48h window on first run, all newly finished ongoing)
    rows = hub.s.q(
        """SELECT j.* FROM jobs j LEFT JOIN job_results r ON r.job_id=j.id
           WHERE j.adopted=0 AND j.state IN ('finished','failed','stopped','lost','refused','preempted')
           AND r.job_id IS NULL ORDER BY j.finished_at DESC LIMIT 40"""
    )
    for r in rows:
        rec = archive_job(hub, dict(r))
        if rec:
            archived.append(rec["job_id"])

    # 2. Read-only mirror of external Colab G4 / local-rig SQLite queue completions
    if g4_db_path and os.path.isfile(g4_db_path):
        try:
            conn = sqlite3.connect(f"file:{g4_db_path}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            try:
                g4_rows = conn.execute(
                    """SELECT task_key, target_pool, work_item, state, claimed_by_slot, result_path,
                       last_error, updated_utc FROM tasks WHERE state IN ('completed','failed')
                       ORDER BY updated_utc DESC LIMIT 40"""
                ).fetchall()
            finally:
                conn.close()
            for r in g4_rows:
                gid = f"g4:{r['task_key']}:{r['state']}"
                if hub.s.one("SELECT 1 n FROM job_results WHERE job_id=?", (gid,)):
                    continue
                artifacts = collect_artifacts([r["result_path"] or ""])
                ts = now()
                rec = {
                    "job_id": gid,
                    "source": f"g4_queue:{r['target_pool']}",
                    "chain_id": None,
                    "name": r["task_key"],
                    "project": "chemistry",
                    "agent": r["claimed_by_slot"] or r["target_pool"],
                    "host": r["target_pool"],
                    "state": "finished" if r["state"] == "completed" else r["state"],
                    "exit_code": 0 if r["state"] == "completed" else 1,
                    "runtime_s": None,
                    "log_path": r["result_path"],
                    "artifacts": artifacts,
                    "summary": (r["last_error"] or f"work {r['work_item'] or '-'} on {r['claimed_by_slot'] or '-'}")[:300],
                    "archived_at": ts,
                }
                hub.s.x(
                    """INSERT OR IGNORE INTO job_results(job_id,source,chain_id,name,project,agent,host,state,exit_code,
                       runtime_s,log_path,artifacts_json,summary,archived_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (gid, rec["source"], None, rec["name"], rec["project"], rec["agent"], rec["host"], rec["state"],
                     rec["exit_code"], None, rec["log_path"], json.dumps(artifacts), rec["summary"], ts),
                )
                _append_jsonl(ledger_path(), rec)
                archived.append(gid)
        except sqlite3.Error:
            pass
    return archived


# ---------- Google quota falloff detection ----------
def google_quota_status(store, use=None):
    """Check whether all non-parked Antigravity (Google) accounts are exhausted (100% or active 429)."""
    from . import handoff
    parked = set(handoff.settings(store).get("parked") or ())
    use = use if use is not None else accounts.usage()
    ag_accts = [a["name"] for a in discovery.accounts() if a["kind"] == "antigravity" and a["name"] not in parked]
    if not ag_accts:
        return {"exhausted": False, "accounts": [], "reason": "no_antigravity_accounts"}
    details = []
    any_room = False
    now_s = time.time()
    for name in ag_accts:
        u = use.get(name) or {}
        lims = u.get("limits") or []
        max_pct = 0
        quota_hit_active = False
        for l in lims:
            k = l.get("key") or ""
            if k.startswith("other_"):
                continue
            if k == "quota" and l.get("resets") and epoch(l["resets"]) > now_s:
                quota_hit_active = True
            elif l.get("used") is not None:
                max_pct = max(max_pct, int(l["used"]))
        has_room = (not quota_hit_active) and (max_pct < 100)
        if has_room:
            any_room = True
        details.append({"account": name, "max_used_pct": max_pct, "quota_hit": quota_hit_active, "has_room": has_room})
    return {
        "exhausted": not any_room,
        "accounts": details,
        "reason": "all_google_accounts_exhausted" if not any_room else "google_available",
    }


def fallback_active(store, use=None):
    """(active: bool, reason: str, quota_info: dict)."""
    cfg = settings(store)
    q = google_quota_status(store, use=use)
    if cfg["mode"] == "off":
        return False, "mode_off", q
    if cfg["mode"] == "on":
        return True, "mode_on", q
    return bool(q["exhausted"]), q["reason"], q


# ---------- Usage-Credit Guard (reserve Antigravity usage credits for allowlisted agents) ----------
CREDIT_GUARD_KEY = "credit_guard_state"


def credit_allowed(store, agent):
    """True if agent is permitted to run Antigravity while Credit Guard is engaged."""
    if not agent or agent.get("provider") != "antigravity":
        return True
    cfg = settings(store)
    allow_p = set(cfg.get("credit_allowed_projects") or ("switchboard",))
    allow_a = set(cfg.get("credit_allowed_agents") or ())
    if (agent.get("project") or "") not in allow_p:
        return False
    if allow_a and agent.get("id") not in allow_a:
        return False
    return True


def credit_blocked(store, agent):
    """Fast DB-only check called by terminals.launch_block/delivery: True if Credit Guard blocks this agent."""
    if not agent or agent.get("provider") != "antigravity":
        return False
    st = store.setting(CREDIT_GUARD_KEY) or {}
    if not st.get("active"):
        return False
    return not credit_allowed(store, agent)


def engage_credit_guard(hub, reason="manual"):
    """Pause + hold + stop non-allowlisted Antigravity agents so only credit_allowed_agents use usage credits."""
    import threading
    s = hub.s
    st = s.setting(CREDIT_GUARD_KEY) or {}
    already_paused = set(st.get("paused_agents") or ())
    newly_paused = []
    stopping = []
    for a in s.agents():
        if a.get("gone") or a.get("provider") != "antigravity":
            continue
        if credit_allowed(s, a):
            continue
        aid = a["id"]
        if not a.get("paused"):
            s.set_agent(aid, paused=1)
            already_paused.add(aid)
            newly_paused.append(aid)
        if getattr(hub, "t", None) and hub.t.running(aid):
            hub.t.hold(aid)
            stopping.append(aid)
            threading.Thread(target=hub.t.exit_cli, args=(aid, True), daemon=True).start()
    was_active = bool(st.get("active"))
    new_st = {
        "active": True,
        "engaged_at": st.get("engaged_at") or now(),
        "updated_at": now(),
        "reason": reason,
        "paused_agents": sorted(already_paused),
    }
    s.set_setting(CREDIT_GUARD_KEY, new_st)
    if not was_active or newly_paused or stopping:
        _append_jsonl(audit_path(), {
            "kind": "credit_guard_engaged", "reason": reason,
            "newly_paused": newly_paused, "stopped_running": stopping,
            "total_darkened": len(already_paused),
        })
        if not was_active:
            allowed_list = list(settings(s).get("credit_allowed_agents") or ())
            allowed_str = ", ".join(allowed_list) if allowed_list else "allowlisted agents"
            msg = (f"Credit Guard ENGAGED ({reason}): paused {len(already_paused)} non-allowlisted Antigravity "
                   f"agent(s) ({len(stopping)} stopped). Only {allowed_str} remain active on Antigravity "
                   f"to shepherd local fallback models & compute queues.")
            hub.notify(None, msg, kind="autopilot", level="info", project="switchboard",
                       idem=f"credit-guard-on:{new_st['engaged_at']}")
            # Wake allowlisted coordinator agents once if present and not paused
            for aid_ok in allowed_list:
                nl = s.agent(aid_ok)
                if nl and not nl.get("gone") and not nl.get("paused"):
                    try:
                        s.enqueue(aid_ok, "[CREDIT GUARD ENGAGED] " + msg + " Run `sb chain` and `sb autopilot` to monitor queues.",
                                  frm="system", idem=f"credit-guard-lead:{aid_ok}:{new_st['engaged_at']}")
                    except Exception:
                        pass
    return new_st


def release_credit_guard(hub, reason="manual"):
    """Disengage Credit Guard and unpause ONLY the agents Credit Guard itself paused."""
    s = hub.s
    st = s.setting(CREDIT_GUARD_KEY) or {}
    to_unpause = list(st.get("paused_agents") or ())
    restored = []
    for aid in to_unpause:
        a = s.agent(aid)
        if a and not a.get("gone"):
            if a.get("paused"):
                s.set_agent(aid, paused=0)
                restored.append(aid)
            if getattr(hub, "t", None):
                hub.t.hold(aid, False)
    s.set_setting(CREDIT_GUARD_KEY, {"active": False, "released_at": now(), "reason": reason, "paused_agents": []})
    if st.get("active"):
        _append_jsonl(audit_path(), {"kind": "credit_guard_released", "reason": reason, "restored": restored})
        hub.notify(None, f"Credit Guard RELEASED ({reason}): restored {len(restored)} Antigravity agent(s).",
                   kind="autopilot", level="info", project="switchboard",
                   idem=f"credit-guard-off:{int(time.time() // 60)}")
    return {"active": False, "restored": restored}


def sync_credit_guard(hub, use=None):
    """Apply credit_guard setting ('on' | 'auto' | 'off') against live Google quota."""
    cfg = settings(hub.s)
    mode = cfg.get("credit_guard", "auto")
    st = hub.s.setting(CREDIT_GUARD_KEY) or {}
    if mode == "on":
        return engage_credit_guard(hub, reason="owner_credits_on")
    if mode == "off":
        return release_credit_guard(hub, reason="owner_credits_off") if st.get("active") else {"active": False}
    # mode == "auto": engage automatically when all Google accounts hit 100% / active 429;
    # never auto-release once engaged until owner runs `sb autopilot credits-off` (prevents surprise credit burn!)
    q = google_quota_status(hub.s, use=use)
    if q["exhausted"]:
        return engage_credit_guard(hub, reason=q["reason"])
    return st if st.get("active") else {"active": False}


# ---------- local model (strictly sandboxed, zero tools, 5-action allowlist) ----------
def _http_json(url, method, path, body=None, timeout=45):
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=timeout)
    try:
        hdrs = {"Accept": "application/json"}
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(raw_body))
        conn.request(method, (parsed.path or "").rstrip("/") + path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        if resp.status >= 400:
            return None, f"HTTP {resp.status}: {raw[:160]}"
        return json.loads(raw), None
    except (OSError, http.client.HTTPException, ValueError) as e:
        return None, str(e)
    finally:
        try:
            conn.close()
        except OSError:
            pass


def probe_local_model(store):
    """Non-waking loopback health probe for local fallback endpoints (never starts a GPU server)."""
    cfg = settings(store)
    candidates = [cfg["local_url"]] if cfg.get("local_url") else list(DEFAULT_LOCAL_URLS)
    for u in candidates:
        parsed = urllib.parse.urlparse(u)
        if (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            continue
        doc, err = _http_json(u, "GET", "/health", timeout=2.0)
        if doc is not None:
            return {"ok": True, "url": u, "status": doc.get("status") or "ok", "backend": doc.get("backend"),
                    "on_demand": bool(doc.get("on_demand")), "model": doc.get("model") or cfg["local_model"]}
    return {"ok": False, "url": candidates[0], "status": "offline", "model": cfg["local_model"]}


def validate_decision(raw_text, *, allowed_job_id=None, allowed_chain_id=None, log_text=""):
    """Parse and strictly enforce the 5-action allowlist on local-model output. Defaults to noop on any violation."""
    if not raw_text or not isinstance(raw_text, str):
        return {"action": "noop", "target_id": None, "reason": "empty local model reply", "rejected": True}
    txt = raw_text.strip()
    # Extract first JSON object if wrapped in code fences or prose
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return {"action": "noop", "target_id": None, "reason": "non-JSON local model reply", "rejected": True}
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return {"action": "noop", "target_id": None, "reason": "invalid JSON from local model", "rejected": True}
    if not isinstance(obj, dict):
        return {"action": "noop", "target_id": None, "reason": "JSON root is not an object", "rejected": True}
    action = str(obj.get("action") or "").strip().lower()
    target = obj.get("target_id")
    reason = " ".join(str(obj.get("reason") or "").split())[:200] or "local fallback decision"
    if action not in ALLOWED_ACTIONS:
        return {"action": "noop", "target_id": None, "reason": f"rejected disallowed action {action!r}", "rejected": True}
    if action == "stop_runaway":
        if not allowed_job_id or str(target) != str(allowed_job_id):
            return {"action": "noop", "target_id": None, "reason": "rejected stop_runaway: target_id mismatch", "rejected": True}
    elif action == "retry_chain":
        if allowed_chain_id is None or str(target) != str(allowed_chain_id):
            return {"action": "noop", "target_id": None, "reason": "rejected retry_chain: target_id mismatch", "rejected": True}
        if NON_RETRYABLE_RE.search(log_text or ""):
            return {"action": "noop", "target_id": None, "reason": "rejected retry_chain: deterministic code/disk/OOM error", "rejected": True}
    elif action == "resume_chain":
        if allowed_chain_id is None or str(target) != str(allowed_chain_id):
            return {"action": "noop", "target_id": None, "reason": "rejected resume_chain: target_id mismatch", "rejected": True}
    return {"action": action, "target_id": target, "reason": reason, "rejected": False}


def consult_local_model(hub, incident_kind, payload_dict, *, allowed_job_id=None, allowed_chain_id=None,
                        log_text="", call_fn=None):
    """Ask the local model (zero tools, strict JSON) to classify one incident, enforcing cooldown and allowlist."""
    cfg = settings(hub.s)
    state = hub.__dict__.setdefault("_autopilot_state", {})
    last_call = state.get("last_local_call", 0.0)
    if time.time() - last_call < cfg["local_cooldown_s"]:
        return {"action": "noop", "target_id": None, "reason": "local model cooldown active", "skipped": True}
    ep = probe_local_model(hub.s) if call_fn is None else {"ok": True, "url": "mock", "model": cfg["local_model"]}
    if not ep["ok"]:
        return {"action": "noop", "target_id": None, "reason": "local model endpoint offline", "skipped": True}
    state["last_local_call"] = time.time()
    user_prompt = json.dumps({"incident": incident_kind, **payload_dict}, ensure_ascii=False, indent=1)[:6000]
    raw_reply = ""
    err = None
    if call_fn is not None:
        raw_reply = call_fn(LOCAL_SYSTEM_PROMPT, user_prompt)
    else:
        req = {
            "model": ep["model"],
            "messages": [
                {"role": "system", "content": LOCAL_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.0,
            "max_tokens": 200,
            "stream": False,
        }
        doc, err = _http_json(ep["url"], "POST", "/v1/chat/completions", body=req, timeout=90)
        if doc and isinstance(doc.get("choices"), list) and doc["choices"]:
            raw_reply = ((doc["choices"][0].get("message") or {}).get("content") or "").strip()
    verdict = validate_decision(raw_reply, allowed_job_id=allowed_job_id, allowed_chain_id=allowed_chain_id,
                                log_text=log_text)
    _append_jsonl(audit_path(), {
        "kind": "local_consult", "incident": incident_kind, "endpoint": ep["url"],
        "allowed_job_id": allowed_job_id, "allowed_chain_id": allowed_chain_id,
        "error": err, "raw": (raw_reply or "")[:400], "verdict": verdict,
    })
    return verdict


# ---------- deterministic runaway & disk guards ----------
def check_disk_safety(hub, mutate=True):
    """Check local / (and optional SB_AUTOPILOT_STORAGE_DIR) free space & inodes; pause local chain pools if critical."""
    cfg = settings(hub.s)
    issues = []
    try:
        st = os.statvfs("/")
        root_gib = (st.f_bavail * st.f_frsize) / (1024 ** 3)
        if root_gib < cfg["min_root_gib"]:
            issues.append(f"/ low disk: {root_gib:.1f} GiB free (< {cfg['min_root_gib']} GiB)")
    except OSError:
        root_gib = None
    storage_gib = None
    storage_inodes = None
    if STORAGE_CHECK_DIR and os.path.isdir(STORAGE_CHECK_DIR):
        try:
            st = os.statvfs(STORAGE_CHECK_DIR)
            storage_gib = (st.f_bavail * st.f_frsize) / (1024 ** 3)
            storage_inodes = st.f_favail
            if storage_gib < cfg["min_storage_gib"]:
                issues.append(f"{STORAGE_CHECK_DIR} low disk: {storage_gib:.1f} GiB free (< {cfg['min_storage_gib']} GiB)")
            if storage_inodes < cfg["min_storage_inodes"]:
                issues.append(f"{STORAGE_CHECK_DIR} low inodes: {storage_inodes} free (< {cfg['min_storage_inodes']})")
        except OSError:
            pass
    if issues and mutate:
        local_hosts = [h["name"] for h in (hosts.load_config().get("hosts") or []) if h.get("local")] or ["local"]
        for lh in local_hosts:
            hub.s.x("UPDATE chain_pools SET paused=1, updated_at=? WHERE host=? AND paused=0", (now(), lh))
        msg = "Autopilot disk/inode guard paused local chain dispatches: " + "; ".join(issues)
        _append_jsonl(audit_path(), {"kind": "disk_brake", "issues": issues})
        hub.notify(None, msg, kind="autopilot", project="switchboard",
                   idem=f"autopilot-disk:{int(time.time() // 3600)}")
    return {"root_gib": round(root_gib, 1) if root_gib is not None else None,
            "storage_gib": round(storage_gib, 1) if storage_gib is not None else None,
            "storage_inodes": storage_inodes, "issues": issues}


def _job_gpu_util(hub, job):
    if not job.get("gpu_uuid") or not job.get("host"):
        return None
    row = hub.s.one("SELECT doc, ok FROM hosts WHERE name=?", (job["host"],))
    if not row or not row["ok"] or not row["doc"]:
        return None
    doc = json.loads(row["doc"])
    for g in doc.get("gpus") or []:
        if g.get("uuid") == job["gpu_uuid"]:
            return g.get("util") if g.get("util") is not None else g.get("gpu_util")
    return None


def _log_progress(hub, job):
    """Inspect recent journal output (and any local log files named in argv) for liveness.
    Returns (latest_epoch_or_None, signature_str)."""
    latest_ts = None
    sig_parts = []
    if job.get("host") and job.get("unit"):
        try:
            h = hosts.host(hosts.load_config(), job["host"])
            rc, out, _ = hosts.run_on(
                h,
                f"journalctl --user -u {shlex.quote(job['unit'])} -n 10 --no-pager -o short-unix 2>/dev/null || true\n",
                timeout=12,
            )
            lines = [l.strip() for l in (out or "").splitlines() if l.strip()]
            if lines:
                sig_parts.append(hashlib.sha256("\n".join(lines[-5:]).encode("utf-8", "replace")).hexdigest()[:16])
                for ln in reversed(lines):
                    m = re.match(r"^(\d{9,11}(?:\.\d+)?)\s+", ln)
                    if m:
                        latest_ts = float(m.group(1))
                        break
                    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\s]*)\s+", ln)
                    if m_iso:
                        ep = epoch(m_iso.group(1))
                        if ep:
                            latest_ts = ep
                            break
        except Exception:
            pass
    try:
        argv_txt = " ".join(json.loads(job.get("argv") or "[]")) if isinstance(job.get("argv"), str) else " ".join(job.get("argv") or [])
    except ValueError:
        argv_txt = ""
    for m in ARTIFACT_PATH_RE.finditer(argv_txt):
        p = m.group(1).rstrip(".,;:)")
        if _is_box_path(p):
            continue
        try:
            if not os.path.isfile(p):
                continue
            real = os.path.realpath(p)
            if _is_box_path(real):
                continue
            st = os.stat(real)
            sig_parts.append(f"{p}:{st.st_size}:{int(st.st_mtime)}")
            if latest_ts is None or st.st_mtime > latest_ts:
                latest_ts = float(st.st_mtime)
        except OSError:
            continue
    return latest_ts, "|".join(sig_parts)


def _unit_is_frozen(hub, job):
    """True iff `job['unit']` is currently cgroup-frozen (e.g. intentionally paused by fleet-priority)."""
    if not job.get("host") or not job.get("unit"):
        return False
    try:
        h = hosts.host(hosts.load_config(), job["host"])
        rc, out, _ = hosts.run_on(
            h,
            f"systemctl --user show -p FreezerState --value -- {shlex.quote(job['unit'])} 2>/dev/null || true\n",
            timeout=8,
        )
        return rc == 0 and (out or "").strip() == "frozen"
    except Exception:
        return False


def _active_remote_children(hub, job):
    """Return sorted unique names of live non-zombie remote-driver processes (ssh/rsync/vastai/...) inside job's cgroup."""
    if not job.get("host") or not job.get("unit"):
        return []
    unit_q = shlex.quote(job["unit"])
    pid_val = int(job.get("pid") or 0)
    cmd = (
        f"cg=$(systemctl --user show -p ControlGroup --value {unit_q} 2>/dev/null || true)\n"
        "pids=\"\"\n"
        "if [ -n \"$cg\" ] && [ -r \"/sys/fs/cgroup$cg/cgroup.procs\" ]; then\n"
        "  pids=$(cat \"/sys/fs/cgroup$cg/cgroup.procs\" 2>/dev/null || true)\n"
        f"elif [ {pid_val} -gt 0 ]; then\n"
        f"  pids=$(ps --ppid {pid_val} -o pid= 2>/dev/null || true)\n"
        "fi\n"
        "for p in $pids; do\n"
        "  [ -r \"/proc/$p/stat\" ] || continue\n"
        "  st=$(sed 's/.*) //' \"/proc/$p/stat\" 2>/dev/null | awk '{print $1}')\n"
        "  [ \"$st\" = \"Z\" ] && continue\n"
        "  cat \"/proc/$p/comm\" 2>/dev/null || true\n"
        "done\n"
    )
    try:
        h = hosts.host(hosts.load_config(), job["host"])
        _, out, _ = hosts.run_on(h, cmd, timeout=10)
    except Exception:
        return []
    found = set()
    for ln in (out or "").splitlines():
        name = ln.strip()
        if name and REMOTE_CHILD_RE.match(name):
            found.add(name)
    return sorted(found)


def _wake_targets_for_job(hub, job):
    """Return deduplicated list of wakeable agent ids: owning agent + project Lead."""
    targets = []
    owner_agent = job.get("agent")
    project = job.get("project")
    candidates = []
    if owner_agent and owner_agent not in ("owner", "system", "autopilot"):
        candidates.append(owner_agent)
    if project and hasattr(hub, "lead_of"):
        try:
            lead = hub.lead_of(project)
            if lead:
                candidates.append(lead)
        except Exception:
            pass
    for aid in candidates:
        if aid in targets:
            continue
        a = hub.s.agent(aid)
        if a and not a.get("gone") and not a.get("paused"):
            targets.append(aid)
    return targets


def _live_vast_warning(hub):
    """If any external live Vast instances are active right now, format an urgent warning suffix."""
    vm = getattr(hub, "vast", None)
    if not vm:
        return ""
    exts = list(getattr(vm, "_external_instances", None) or ())
    if not exts:
        return ""
    parts = [
        f"#{e.get('id')} ({e.get('num_gpus', 1)}x {e.get('gpu_name') or 'GPU'}, "
        f"${float(e.get('dph') or 0):.2f}/h, util={float(e.get('gpu_util') or 0):.0f}%"
        + (f", label={e['label']}" if e.get("label") else "") + ")"
        for e in exts[:6]
    ]
    return " LIVE EXTERNAL VAST INSTANCE(S) DETECTED — verify or destroy immediately to prevent orphan spend: " + "; ".join(parts)


def _notify_job_stopped(hub, job, kind, reason, log_p=None):
    """Mandatory owner inbox alert + direct sb wakeup to BOTH owning agent and project Lead whenever autopilot stops a job."""
    if (job.get("agent") or "") == "sb-local-checks":
        return []
    jid = job["id"]
    project = job.get("project") or "switchboard"
    vast_warn = _live_vast_warning(hub)
    log_note = f" Log saved at {log_p}." if log_p else ""
    msg = (f"Autopilot stopped job {jid} ({job.get('name')} on {job.get('host')}, owner={job.get('agent') or 'owner'}): "
           f"{reason}.{log_note}{vast_warn}")
    hub.notify(job.get("agent"), msg, kind="autopilot", level="info", project=project, idem=f"autopilot-stop:{kind}:{jid}")
    woken = []
    for aid in _wake_targets_for_job(hub, job):
        try:
            hub.s.enqueue(aid, f"[AUTOPILOT JOB STOPPED] {msg}", frm="system",
                          idem=f"autopilot-stop-wake:{kind}:{jid}:{aid}")
            woken.append(aid)
        except Exception:
            pass
    vm = getattr(hub, "vast", None)
    if vm and hasattr(vm, "wake"):
        try:
            argv_s = str(job.get("argv") or "")
            if getattr(vm, "_external_instances", None) or "vast" in (job.get("name") or "").lower() or "vast" in argv_s.lower():
                vm.wake()
        except Exception:
            pass
    return woken


def check_runaways(hub, *, use_local_fallback=False, local_call_fn=None):
    """Detect over-runtime or zero-progress stalled non-adopted/non-protected jobs; ALWAYS save logs and wake owner+Lead."""
    cfg = settings(hub.s)
    state = hub.__dict__.setdefault("_autopilot_state", {})
    progress = state.setdefault("job_progress", {})  # jid -> {cpu_s, last_active_ts, triaged_at, log_sig, ...}
    actions = []
    now_s = time.time()
    running = [dict(r) for r in hub.s.q(
        "SELECT * FROM jobs WHERE state='running' AND adopted=0 AND COALESCE(protected,0)=0"
    )]
    alive_ids = {j["id"] for j in running}
    for old_id in list(progress):
        if old_id not in alive_ids:
            progress.pop(old_id, None)

    for j in running:
        jid = j["id"]
        if KEEP_UNITS_RE.search(j.get("name") or ""):
            continue  # never treat keepers/servers/daemons as runaways
        started = epoch(j.get("started_at"))
        runtime_s = (now_s - started) if started else 0.0
        max_s = float(j.get("hours") or jobs.DEFAULT_HOURS) * 3600.0

        # Hard Guard 1: ran >10 min past declared --hours (systemd RuntimeMaxSec backstop)
        if started and runtime_s > max_s + 600:
            log_p, _ = save_job_log(hub, j, lines=120, suffix=".prestop")
            reason = f"exceeded declared --hours ({j.get('hours')}h)"
            try:
                jobs.stop(hub, jid, "autopilot", reason=f"{reason}; log saved")
                woken = _notify_job_stopped(hub, j, "overtime", reason, log_p=log_p)
                rec = {"kind": "stop_overtime", "job_id": jid, "name": j["name"], "log_path": log_p, "woken": woken}
                _append_jsonl(audit_path(), rec)
                actions.append(rec)
            except Exception:
                pass
            continue

        # Explicit opt-out: --remote-driver / --no-stall-kill keeps --hours backstop above, skips stall kills
        if j.get("no_stall_kill"):
            continue

        # Track CPU/GPU activity delta
        cpu_cur = float(j.get("cpu_s") or 0.0)
        gutil = _job_gpu_util(hub, j)
        tr = progress.get(jid)
        if not tr:
            progress[jid] = {"cpu_s": cpu_cur, "last_active_ts": now_s, "triaged_at": 0.0,
                             "log_sig": "", "log_checked_at": 0.0, "remote_warned_at": 0.0}
            continue
        made_progress = (cpu_cur > tr["cpu_s"] + 1.0) or (gutil is not None and gutil >= 2)
        if made_progress:
            tr["cpu_s"] = cpu_cur
            tr["last_active_ts"] = now_s
            continue

        idle_min = (now_s - tr["last_active_ts"]) / 60.0
        probe_after_min = min(10.0, float(cfg["stall_min"]))
        if idle_min >= probe_after_min and (now_s - tr.get("log_checked_at", 0.0)) >= 300.0:
            tr["log_checked_at"] = now_s
            last_log_ts, log_sig = _log_progress(hub, j)
            prev_sig = tr.get("log_sig") or ""
            if log_sig and prev_sig and log_sig != prev_sig:
                tr["last_active_ts"] = now_s
            elif last_log_ts and last_log_ts > tr["last_active_ts"]:
                tr["last_active_ts"] = last_log_ts
            if log_sig:
                tr["log_sig"] = log_sig
            idle_min = (now_s - tr["last_active_ts"]) / 60.0

        if idle_min < cfg["stall_min"]:
            continue

        # Final liveness gate right at stall/hard-stall threshold: check log progress AND active SSH/remote children.
        last_log_ts, log_sig = _log_progress(hub, j)
        prev_sig = tr.get("log_sig") or ""
        if log_sig and prev_sig and log_sig != prev_sig:
            tr["last_active_ts"] = now_s
            tr["log_sig"] = log_sig
            continue
        if last_log_ts and (now_s - last_log_ts) < cfg["stall_min"] * 60.0:
            tr["last_active_ts"] = max(tr["last_active_ts"], last_log_ts)
            if log_sig:
                tr["log_sig"] = log_sig
            continue
        if log_sig:
            tr["log_sig"] = log_sig

        if _unit_is_frozen(hub, j):
            # Intentionally cgroup-frozen by fleet-priority; never stall-kill while paused.
            tr["last_active_ts"] = now_s
            continue

        remote_procs = _active_remote_children(hub, j)
        if remote_procs:
            # Active SSH/scp/rsync/vastai child: NEVER stall-kill a remote supervisor on ~0% local CPU!
            if idle_min >= cfg["hard_stall_min"] and (now_s - tr.get("remote_warned_at", 0.0)) >= 3600.0:
                tr["remote_warned_at"] = now_s
                proj = j.get("project") or "switchboard"
                adv = (f"Remote/SSH driver job {jid} ({j['name']} on {j['host']}) has live child process(es) "
                       f"{', '.join(remote_procs)} with no local CPU/log change for {int(idle_min)} min — "
                       f"NOT killed by autopilot. Verify remote progress or launch with --remote-driver.")
                hub.notify(j.get("agent"), adv, kind="autopilot", level="info", project=proj,
                           idem=f"autopilot-remote-quiet:{jid}:{int(now_s // 3600)}")
                for aid in _wake_targets_for_job(hub, j):
                    try:
                        hub.s.enqueue(aid, f"[AUTOPILOT REMOTE CHECK] {adv}", frm="system",
                                      idem=f"autopilot-remote-wake:{jid}:{int(now_s // 3600)}:{aid}")
                    except Exception:
                        pass
                rec = {"kind": "remote_driver_exempt", "job_id": jid, "name": j["name"],
                       "remote_procs": remote_procs, "idle_min": round(idle_min, 1)}
                _append_jsonl(audit_path(), rec)
                actions.append(rec)
            continue

        # Suspected stall: always capture log tail first
        log_p, log_txt = save_job_log(hub, j, lines=80, suffix=".stall")
        if use_local_fallback and (now_s - tr.get("triaged_at", 0.0)) >= 1800:
            tr["triaged_at"] = now_s
            verdict = consult_local_model(
                hub, "suspected_runaway_job",
                {"job_id": jid, "name": j["name"], "host": j["host"], "idle_min": round(idle_min, 1),
                 "runtime_min": round(runtime_s / 60.0, 1), "gpu_util": gutil, "log_tail": log_txt[-2500:]},
                allowed_job_id=jid, log_text=log_txt, call_fn=local_call_fn,
            )
            if verdict["action"] == "stop_runaway":
                try:
                    jobs.stop(hub, jid, "autopilot", reason=f"runaway stopped ({verdict['reason']}); log saved at {log_p}")
                    woken = _notify_job_stopped(hub, j, "local_runaway", verdict["reason"], log_p=log_p)
                    rec = {"kind": "local_stop_runaway", "job_id": jid, "reason": verdict["reason"],
                           "log_path": log_p, "woken": woken}
                    _append_jsonl(audit_path(), rec)
                    actions.append(rec)
                except Exception:
                    pass
                continue
            elif verdict["action"] == "page_owner":
                hub.notify(j.get("agent"), f"Autopilot flagged stalled job {jid} ({j['name']} on {j['host']}): {verdict['reason']}",
                           kind="autopilot", project=j.get("project") or "switchboard",
                           idem=f"autopilot-stall:{jid}:{int(now_s // 3600)}")
                actions.append({"kind": "page_owner", "job_id": jid, "reason": verdict["reason"]})
                continue

        # Deterministic hard ceiling: >= hard_stall_min (default 90m) with zero CPU, <1% GPU, unchanged log, no remote child
        if idle_min >= cfg["hard_stall_min"]:
            try:
                reason = f"zero CPU/GPU/log progress for {int(idle_min)} min"
                jobs.stop(hub, jid, "autopilot", reason=f"{reason}; log preserved at {log_p}")
                woken = _notify_job_stopped(hub, j, "hard_stall", reason, log_p=log_p)
                rec = {"kind": "hard_stop_stall", "job_id": jid, "name": j["name"],
                       "idle_min": round(idle_min, 1), "log_path": log_p, "woken": woken}
                _append_jsonl(audit_path(), rec)
                actions.append(rec)
            except Exception:
                pass
    return actions


def triage_failed_chains(hub, *, use_local_fallback=False, local_call_fn=None):
    """When in local fallback mode, let the sandboxed local model classify recently failed chains (retry vs page vs noop)."""
    if not use_local_fallback:
        return []
    chains.init(hub.s)
    state = hub.__dict__.setdefault("_autopilot_state", {})
    seen = state.setdefault("triaged_chains", set())
    actions = []
    failed = [dict(r) for r in hub.s.q(
        "SELECT * FROM chain_tasks WHERE state='failed' ORDER BY updated_at DESC LIMIT 10"
    )]
    for t in failed:
        key = (t["id"], t.get("updated_at"))
        if key in seen:
            continue
        seen.add(key)
        log_txt = ""
        if t.get("job_id"):
            r = hub.s.one("SELECT log_path FROM job_results WHERE job_id=?", (t["job_id"],))
            if r and r["log_path"] and os.path.isfile(r["log_path"]):
                try:
                    log_txt = open(r["log_path"], encoding="utf-8", errors="replace").read()[-2500:]
                except OSError:
                    pass
        verdict = consult_local_model(
            hub, "failed_chain_task",
            {"chain_id": t["id"], "name": t["name"], "pool": t["pool"], "attempts": t["attempts"],
             "max_attempts": t["max_attempts"], "last_error": t.get("last_error"), "log_tail": log_txt},
            allowed_chain_id=t["id"], log_text=(t.get("last_error") or "") + "\n" + log_txt,
            call_fn=local_call_fn,
        )
        if verdict["action"] == "retry_chain":
            try:
                chains.action(hub, t["id"], "retry", who="autopilot")
                actions.append({"kind": "local_retry_chain", "chain_id": t["id"], "reason": verdict["reason"]})
            except Exception:
                pass
        elif verdict["action"] == "page_owner":
            hub.notify(t.get("agent"), f"Autopilot: chain #{t['id']} ({t['name']} on {t['pool']}) needs attention: {verdict['reason']}",
                       kind="autopilot", project=t.get("project") or "switchboard",
                       idem=f"autopilot-chain:{t['id']}:{t.get('updated_at')}")
            actions.append({"kind": "page_owner", "chain_id": t["id"], "reason": verdict["reason"]})
    return actions


def tick(hub, *, use=None, local_call_fn=None):
    """One hub fleet_tick pass: archive results, enforce credit/disk/runaway guards, and run local fallback when active."""
    init(hub.s)
    cfg = settings(hub.s)
    archived = archive_completed_jobs(hub)
    cg = sync_credit_guard(hub, use=use)
    disk = check_disk_safety(hub, mutate=True)
    active, reason, _ = fallback_active(hub.s, use=use)
    if cg.get("active") and cfg["mode"] != "off":
        active, reason = True, f"credit_guard:{cg.get('reason') or 'on'}"
    runaways = check_runaways(hub, use_local_fallback=active, local_call_fn=local_call_fn)
    triaged = triage_failed_chains(hub, use_local_fallback=active, local_call_fn=local_call_fn)
    return {"archived": archived, "credit_guard": cg, "disk": disk, "fallback_active": active,
            "fallback_reason": reason, "runaways": runaways, "triaged": triaged}


# ---------- views ----------
def status(hub):
    init(hub.s)
    cfg = settings(hub.s)
    active, reason, quota = fallback_active(hub.s)
    cg = hub.s.setting(CREDIT_GUARD_KEY) or {"active": False, "paused_agents": []}
    if cg.get("active") and cfg["mode"] != "off":
        active, reason = True, f"credit_guard:{cg.get('reason') or 'on'}"
    ep = probe_local_model(hub.s)
    disk = check_disk_safety(hub, mutate=False)
    total_res = hub.s.one("SELECT COUNT(*) n FROM job_results")["n"]
    recent_res = hub.s.q("SELECT * FROM job_results ORDER BY archived_at DESC LIMIT 8")
    recent_audit = []
    if os.path.isfile(audit_path()):
        try:
            with open(audit_path(), encoding="utf-8", errors="replace") as f:
                lines = [l.strip() for l in f if l.strip()][-10:]
            for l in lines:
                try:
                    recent_audit.append(json.loads(l))
                except ValueError:
                    pass
        except OSError:
            pass
    return {
        "settings": cfg,
        "credit_guard": cg,
        "fallback_active": active,
        "fallback_reason": reason,
        "google_quota": quota,
        "local_model": ep,
        "disk": disk,
        "results_total": total_res,
        "ledger_path": ledger_path(),
        "audit_path": audit_path(),
        "recent_results": [dict(r, artifacts=json.loads(r["artifacts_json"] or "[]")) for r in recent_res],
        "recent_audit": recent_audit,
    }


def results(hub, limit=30, project=None):
    init(hub.s)
    limit = max(1, min(int(limit), 200))
    q = "SELECT * FROM job_results"
    args = []
    if project:
        q += " WHERE project=?"
        args.append(project)
    q += " ORDER BY archived_at DESC LIMIT ?"
    args.append(limit)
    rows = hub.s.q(q, tuple(args))
    return {"ledger_path": ledger_path(),
            "results": [dict(r, artifacts=json.loads(r["artifacts_json"] or "[]")) for r in rows]}
