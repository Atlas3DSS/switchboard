"""Jobs: the one way to launch work (docs/FLEET.md, section 3).

`sb run` records a job owned by an agent and project, the hub places it on a host from the inventory (hosts.py)
after the host's reserve and the reservations of running jobs, and launches it there as a transient user unit
`sb-job-<id>` inside `switchboard-jobs.slice` with CPUWeight, MemoryMax, RuntimeMaxSec, KillMode=control-group
and `ConditionPathExists=!$STATE/HALT`, so a halt raised between placement and start leaves it unstarted. The
unit keeps its result (remain-after-exit) until the hub has read it; then the hub collects it.

States: queued (no host has room, with the reason) -> running -> finished | failed | stopped | lost (unit gone
without a result) | refused (HALT was raised when it tried to start). Adopted jobs are existing units the hub
only watches; they finish when their unit leaves.
"""
import json
import math
import os
import re
import shlex
import threading
import time

from . import collar, hosts, placers
from .store import epoch, new_id, now

_launching, _launching_lock = set(), threading.Lock()  # jobs a launch_queued call is working on right now

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,40}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_.@:\\-]+\.(service|scope)$")
# Board lease errors where the queued board_id is dead/reaped (e.g. abandoned while held by RAM guard) and safe to re-submit.
# Never includes leased/running so we never double-book a live lease.
BOARD_DEAD_RE = re.compile(
    r"(?:is (?:cancelled|released|expired|completed|failed), not queued|unknown job |must be acquired from its target host)",
    re.I,
)
OPEN = ("queued", "running", "stopping")
FINAL = ("finished", "failed", "stopped", "lost", "refused", "preempted")
LOST_AFTER_S = 3 * hosts.PROBE_S + 10
DEFAULT_HOURS = 12.0
MAX_HOURS = 24 * 30
# sb itself, for jobs that call `sb send` / `sb notify`: a unit gets the user manager's PATH, which lacks this
# directory, so `sb` was "No such file or directory" inside every job (mtp-update's wave_watch, 2026-11-02).
SB_BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")
SLICE_DESCRIPTION = "Switchboard jobs: work launched with sb run (docs/FLEET.md)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, name TEXT, project TEXT, agent TEXT, host TEXT, unit TEXT, cwd TEXT, argv TEXT,
  threads INTEGER, mem_mib INTEGER, gpu_mib INTEGER, gpu_uuid TEXT, hours REAL, state TEXT, reason TEXT,
  adopted INTEGER DEFAULT 0, collect INTEGER DEFAULT 0, pid INTEGER, invocation TEXT, cpu_s REAL, mem_cur_mib INTEGER,
  exit_code INTEGER, created_at TEXT, started_at TEXT, finished_at TEXT, last_seen TEXT, host_pref TEXT, stopped_by TEXT);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, host);
"""


def _row(hub, jid):
    r = hub.s.one("SELECT * FROM jobs WHERE id=?", (jid,))
    if not r:
        raise LookupError(f"no job {jid}")
    return dict(r)


def _set(hub, jid, **kw):
    cols = ", ".join(f"{k}=?" for k in kw)
    hub.s.x(f"UPDATE jobs SET {cols} WHERE id=?", (*[json.dumps(v) if isinstance(v, (list, dict)) else v
                                                     for v in kw.values()], jid))


def view(r):
    v = {k: r.get(k) for k in ("id", "name", "project", "agent", "host", "unit", "cwd", "threads", "mem_mib", "gpu_mib",
                               "gpu_uuid", "hours", "state", "reason", "pid", "invocation", "cpu_s", "mem_cur_mib",
                               "exit_code", "created_at", "started_at", "finished_at", "last_seen", "host_pref",
                               "stopped_by")}
    v["adopted"] = bool(r.get("adopted"))
    v["protected"] = bool(r.get("protected"))
    v["no_stall_kill"] = bool(r.get("no_stall_kill"))
    v["strict_ram"] = bool(r.get("strict_ram"))
    v["min_cc"] = r.get("min_cc")
    v["exclude_hosts"] = json.loads(r.get("exclude_hosts") or "[]")
    v["board_id"], v["board_host"], v["lane"], v["placer"] = r.get("board_id"), r.get("board_host"), r.get("lane"), r.get("placer")
    v["gpu_pin"] = r.get("gpu_pin")
    v["launch_profile"] = r.get("launch_profile") or ""
    try:
        v["env_keys"] = sorted(json.loads(r.get("env_json") or "{}").keys())
    except ValueError:
        v["env_keys"] = []
    v["liveness_check_s"] = int(r["liveness_check_s"]) if r.get("liveness_check_s") is not None else 0
    v["liveness_status"] = r.get("liveness_status") or ""
    v["eta_cap_hours"] = float(r["eta_cap_hours"]) if r.get("eta_cap_hours") is not None else None
    v["progress_regex"] = r.get("progress_regex") or ""
    v["eta_alerted_at"] = r.get("eta_alerted_at") or ""
    v["fail_regex"] = r.get("fail_regex") or ""
    v["watch_children"] = bool(r.get("watch_children"))
    v["fail_regex_alerted_at"] = r.get("fail_regex_alerted_at") or ""
    v["cpus"] = json.loads(r.get("cpus") or "null")
    v["argv"] = json.loads(r.get("argv") or "[]")
    v["open"] = r.get("state") in OPEN
    start, end = epoch(r.get("started_at")), epoch(r.get("finished_at"))
    v["runtime_s"] = int((end or time.time()) - start) if start else None
    return v


# ---------- submit and place ----------
def submit(hub, b):
    """sb run: validate, record, and try to launch right away. Returns the job view (queued if nothing fits)."""
    actor = b.get("from") or b.get("agent")
    collar.check_egress(hub, actor, "jobs", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
    name = (b.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise ValueError("--name: letters, digits, . _ - up to 40 characters, starting with a letter or digit")
    argv = b.get("argv") or []
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError("a command is required after --")
    threads = int(b["threads"]) if b.get("threads") is not None else 1
    mem_mib = int(b["mem_mib"]) if b.get("mem_mib") is not None else 2048
    gpu_mib = int(b["gpu_mib"]) if b.get("gpu_mib") is not None else None
    hours = float(b["hours"]) if b.get("hours") is not None else DEFAULT_HOURS
    if not (1 <= threads <= 4096) or not (64 <= mem_mib <= 16 * 1024 * 1024) or not (0.01 <= hours <= MAX_HOURS):
        raise ValueError("--threads 1..4096, --mem at least 0.0625 GiB, --hours 0.01..720")
    if gpu_mib is not None and not (64 <= gpu_mib <= 4 * 1024 * 1024):
        raise ValueError("--gpu: VRAM in GiB, at least 0.0625")
    cwd = b.get("cwd") or os.path.expanduser("~")
    if not cwd.startswith("/"):
        raise ValueError("--cwd must be absolute")
    lane = b.get("lane")
    if lane not in (None, "batch", "interactive"):
        raise ValueError("--lane is batch or interactive")
    protected = 1 if b.get("protected") else 0
    no_stall_kill = 1 if (b.get("no_stall_kill") or b.get("remote_driver")) else 0
    strict_ram = 1 if b.get("strict_ram") else 0
    min_cc = hosts.parse_cc(b.get("min_cc")) if b.get("min_cc") not in (None, "") else None
    if min_cc is not None and not gpu_mib:
        raise ValueError("--min-cc needs --gpu (minimum CUDA compute capability, e.g. 80, 86, 89, 120)")
    raw_excl = b.get("exclude_hosts") or []
    if isinstance(raw_excl, str):
        raw_excl = [x.strip() for x in raw_excl.split(",") if x.strip()]
    if not isinstance(raw_excl, list) or not all(isinstance(x, str) for x in raw_excl):
        raise ValueError("--exclude-host must be host name(s)")
    exclude_hosts = sorted({x.strip() for x in raw_excl if x.strip()})
    gpu_pin = (b.get("gpu_uuid") or "").strip() or None
    if gpu_pin and not gpu_mib:
        raise ValueError("--gpu-uuid needs --gpu (the VRAM the job holds on that card)")
    if gpu_pin and not re.fullmatch(r"GPU-[\w-]+", gpu_pin):
        raise ValueError("--gpu-uuid: a card UUID as nvidia-smi prints it (GPU-...)")
    agent = b.get("agent") or "owner"
    project = b.get("project")
    if not project:
        a = hub.s.agent(agent)
        project = a["project"] if a else None
    cfg = hosts.load_config()
    if lane is None:  # a priority project's GPU job takes the board's interactive lane, which can checkpoint batch work
        lane = "interactive" if project in (cfg["jobs"].get("priority_projects") or []) else "batch"
    host_pref = b.get("host") or b.get("host_pref") or None
    if host_pref:
        hosts.host(cfg, host_pref)  # raises LookupError
        if host_pref in exclude_hosts:
            raise ValueError(f"--host {host_pref} conflicts with --exclude-host {host_pref}")
    for eh in exclude_hosts:
        hosts.host(cfg, eh)  # raises LookupError if unknown host
    state, halted = hosts.halt_state(hub), hosts.halted_hosts(hub, cfg)
    if state and (host_pref in halted if host_pref else not [h for h in cfg["hosts"] if h["name"] not in halted and h["name"] not in exclude_hosts]):
        where = f"on {host_pref}" if host_pref else "on every eligible host"
        raise ValueError(f"HALT raised by {state['by']} at {state['at']} {where}: {state.get('reason') or 'no reason'}; "
                         "nothing launches there until `sb unhalt`")
    # Invariant (1): static infeasibility reject at submit (fail fast, never queue an impossible job).
    eligible_cfg = [h for h in cfg["hosts"]
                    if (not host_pref or h["name"] == host_pref) and h["name"] not in exclude_hosts]
    if eligible_cfg:
        hrows = {r["name"]: r for r in hub.s.q("SELECT name, doc, ok FROM hosts")}
        probed = []
        for hc in eligible_cfg:
            hr = hrows.get(hc["name"])
            if hr and hr["ok"] and hr["doc"]:
                try:
                    probed.append((hc, hosts.capacity(hc, json.loads(hr["doc"]))))
                except (ValueError, KeyError, TypeError):
                    pass
        if probed:
            pnames = [hc["name"] for hc, _ in probed]
            ram_totals = [int((cap.get("ram_total_gib") or 0) * 1024) for _, cap in probed if (cap.get("ram_total_gib") or 0) > 0]
            if ram_totals and mem_mib > max(ram_totals):
                raise ValueError(
                    f"statically infeasible: --mem {mem_mib / 1024:.1f} GiB exceeds maximum host total RAM "
                    f"{max(ram_totals) / 1024:.1f} GiB across eligible hosts ({', '.join(pnames)})"
                )
            if gpu_mib:
                matching_gpus = []
                for _, cap in probed:
                    for g in cap.get("gpus") or []:
                        if gpu_pin and g.get("uuid") != gpu_pin:
                            continue
                        if min_cc and (g.get("compute_cap") or 0) < min_cc:
                            continue
                        if g.get("vram_total_mib"):
                            matching_gpus.append(g)
                if matching_gpus:
                    max_vram = max(int(g["vram_total_mib"]) for g in matching_gpus)
                    if gpu_mib > max_vram:
                        raise ValueError(
                            f"statically infeasible: --gpu {gpu_mib / 1024:.1f} GiB exceeds maximum card VRAM "
                            f"{max_vram / 1024:.1f} GiB across eligible hosts ({', '.join(pnames)})"
                        )
                elif len(probed) == len(eligible_cfg):
                    detail = f" (gpu={gpu_pin})" if gpu_pin else (f" (sm>={min_cc})" if min_cc else "")
                    raise ValueError(
                        f"statically infeasible: no eligible host ({', '.join(pnames)}) has a matching GPU{detail}"
                    )
    # Immutable named launch profile preflight & pinned env injection (owner directive 2026-12-28 09:35 PST)
    from . import launch_profiles as _lp
    launch_profile = (b.get("launch_profile") or b.get("profile") or "").strip()
    caller_env = _lp._norm_env(b.get("env"))
    live_s_in = b.get("liveness_check_s")
    if launch_profile:
        pf = _lp.preflight(
            hub.s, project or "*", launch_profile,
            argv=argv, env=caller_env,
            verify_local_files=(not host_pref or host_pref == "devbox"),
            raise_on_fail=True,
        )
        merged_env = pf["merged_env"]
        live_s = int(live_s_in) if live_s_in is not None else int(pf["liveness_check_s"])
        prof_fail_rx = pf.get("fail_regex") or ""
        prof_watch_ch = bool(pf.get("watch_children"))
    else:
        merged_env = caller_env
        live_s = int(live_s_in) if live_s_in is not None else (15 if gpu_mib else 0)
        prof_fail_rx = ""
        prof_watch_ch = False
    if not (0 <= live_s <= 120):
        raise ValueError("liveness_check_s must be 0..120")

    eta_cap_in = b.get("eta_cap_hours") if b.get("eta_cap_hours") is not None else b.get("eta_cap_h")
    eta_cap_hours = None
    if eta_cap_in is not None and str(eta_cap_in).strip() != "":
        eta_cap_hours = float(eta_cap_in)
        if eta_cap_hours <= 0 or eta_cap_hours > 10000:
            raise ValueError("--eta-cap-h must be > 0 and <= 10000")
    progress_regex = str(b.get("progress_regex") or "").strip()[:300]
    if progress_regex:
        try:
            comp_pr = re.compile(progress_regex)
        except re.error as e:
            raise ValueError(f"invalid --progress-regex {progress_regex!r}: {e}")
        if comp_pr.groups < 1:
            raise ValueError("--progress-regex must contain at least one capturing group for progress percent")
    fail_regex = str(b.get("fail_regex") if b.get("fail_regex") is not None else prof_fail_rx).strip()[:400]
    if fail_regex:
        try:
            re.compile(fail_regex)
        except re.error as e:
            raise ValueError(f"invalid --fail-regex {fail_regex!r}: {e}")
    watch_children = 1 if (bool(b.get("watch_children")) or prof_watch_ch) else 0

    # Mandatory stack-wide Coprocessor Axiom 0 + Axiomatics + Axiom gate (NO EXCEPTIONS, even without league config)
    from . import coprocessor_axiom as _cax
    axiom_cert_id = (b.get("axiom_cert_id") or b.get("axiom_cert") or "").strip()
    if not project:
        _cax.enforce_launch_gate(
            hub.s, "", name=name, argv=argv, division=(b.get("division") or ""),
            axiom_cert_id=axiom_cert_id,
            receipt_path=(b.get("receipt_path") or b.get("receipt") or ""),
            attest_id=(b.get("attest_id") or b.get("attest") or ""),
            env=merged_env, raise_on_fail=True,
        )

    # Fail-closed deterministic league launch gates (Axiom 0 coprocessor gate, Jan-7 private hold, zero-Hutter-leak, brine/nogoods, Sutton gate).
    if project:
        from . import barrier as _barrier, league as _league
        is_priv = bool(b.get("_is_owner") or _barrier.unlimited(project))
        _league.check_launch_gates(
            hub.s, project, name=name, argv=argv, cwd=cwd,
            division=(b.get("division") or None),
            regime=(b.get("regime") or ""),
            attest_id=(b.get("attest_id") or b.get("attest") or ""),
            receipt_path=(b.get("receipt_path") or b.get("receipt") or ""),
            axiom_cert_id=axiom_cert_id,
            env=merged_env,
            allow_nogood=bool(b.get("allow_nogood")),
            allow_private_hold=bool(b.get("allow_private_hold")),
            is_privileged=is_priv,
            host_triggered=bool(b.get("_host_publish_trigger")),
        )
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, actor, "jobs", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
        jid = new_id("job")
        with hub.s.tx():
            hub.s.x("INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,state,reason,"
                    "created_at,host_pref,lane,protected,gpu_pin,no_stall_kill,min_cc,exclude_hosts,strict_ram,"
                    "launch_profile,env_json,liveness_check_s,liveness_status,eta_cap_hours,progress_regex,"
                    "eta_alerted_at,fail_regex,watch_children,fail_regex_alerted_at) "
                    "VALUES(?,?,?,?,NULL,?,?,?,?,?,?,?,'queued','not placed yet',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'',?,?,'')",
                    (jid, name, project, agent, f"sb-job-{jid}.service", cwd, json.dumps(argv), threads, mem_mib, gpu_mib,
                     hours, now(), host_pref, lane, protected, gpu_pin, no_stall_kill, min_cc, json.dumps(exclude_hosts), strict_ram,
                     launch_profile, json.dumps(merged_env, sort_keys=True), live_s, ("pending" if live_s > 0 else ""),
                     eta_cap_hours, progress_regex, fail_regex, watch_children))
    launch_queued(hub, cfg, only=jid)
    out = view(_row(hub, jid))
    from . import league
    lev = league.check_leverage_guard(
        hub.s, project, name=name, argv=argv,
        host=host_pref or out.get("host") or "", hours=hours, gpu_mib=gpu_mib,
        division=b.get("division") or None,
    )
    if lev.get("flagged"):
        out["warning"] = lev["warning"]
        out["leverage_guard"] = lev
    return out


MEM_SETTLE_S = 20 * 60          # a job holds its full declared memory for its first 20 minutes
MEM_HEADROOM, MEM_HEADROOM_MIB = 1.25, 2048


def mem_hold_mib(declared, peak, started_at, now=None):
    """RAM the hub books for a running job. Until it has run MEM_SETTLE_S: its declaration. After that: its observed
    peak (the unit's MemoryPeak) plus headroom (x1.25, at least 2 GiB), never above the declaration. The unit keeps
    MemoryMax = its declaration, so the job can still grow to it; MemAvailable is still checked live in place().
    2026-11-03 (owner): chemistry-registry-ablation declared 96 GiB and peaked at 7.5 GiB; its declaration kept multi-GPU host
    "12233 MiB free" with ~180 GiB available, and two V100s sat idle while steering cards waited."""
    if peak is None or not started_at:
        return declared
    if (time.time() if now is None else now) - epoch(started_at) < MEM_SETTLE_S:
        return declared
    return min(declared, max(int(peak * MEM_HEADROOM), peak + MEM_HEADROOM_MIB))


CPU_SETTLE_S = 20 * 60          # a job holds its declared threads for its first 20 minutes
CPU_HEADROOM = 1.25
GPU_SETTLE_S = 20 * 60
GPU_HEADROOM, GPU_HEADROOM_MIB = 1.25, 2048


def thread_hold(declared, cpu_s, started_at, now=None):
    """Threads the hub books for a running job (owner 2026-11-19: "over allocation that the agent doesn't use ... claw
    back without killing a process that isn't fully using what it originally estimated"). Until CPU_SETTLE_S: its
    declaration. After that: its average use since start (the unit's CPUUsageNSec / run time) x1.25, rounded up, at
    least 1, never above the declaration. Nothing is changed on the unit: its AllowedCPUs/limits stay, so it can still
    use what it declared; live load is still counted in place(), and fleet-priority freezes lower tiers on contention."""
    if cpu_s is None or not started_at or not declared:
        return declared
    ran = (time.time() if now is None else now) - epoch(started_at)
    if ran < CPU_SETTLE_S:
        return declared
    return min(declared, max(1, math.ceil(cpu_s / ran * CPU_HEADROOM)))


GPU_MIN_REALIZED_MIB = 1024       # ignore bare CUDA init context or inter-model zero-VRAM dips
GPU_MIN_REALIZED_FRACTION = 0.15
GPU_STEADY_S = 5 * 60             # require 5 min of non-climbing VRAM before downward shrinkage
GPU_STEADY_CLIMB_RATIO = 1.05


def gpu_hold_mib(held, realized, settled, steady=True):
    """VRAM booked on a card once every job holding it has run GPU_SETTLE_S AND held steady without climbing:
    what is really there x1.25 (at least +2 GiB), never above the declarations. Before that, with no reading,
    while VRAM is still climbing during cold weight load, or when only a bare CUDA context / inter-model dip is
    visible (< max(1 GiB, 15% of held)), keep the declarations."""
    if not settled or not steady or realized is None:
        return held
    if realized < min(held, max(GPU_MIN_REALIZED_MIB, int(held * GPU_MIN_REALIZED_FRACTION))):
        return held
    return min(held, max(int(realized * GPU_HEADROOM), realized + GPU_HEADROOM_MIB))


def reserved(hub, host, doc=None):
    """What running (and launching) jobs on a host hold: declared totals, and the part not yet visible in the
    probe (declared minus the unit's measured memory, declared minus the card's measured VRAM).

    VRAM is realized per card, not per pid: a job's VRAM usually sits in a child of the unit's main pid, and
    Windows WSL host (Windows nvidia-smi) attributes nothing to any pid, so matching the job's pid found 0 MiB realized,
    the whole lease stayed 'unrealized' on top of the real usage, and every request on that card was refused
    with VRAM physically free (atlas-labels-mike on Mike, 2026-11-02). Realized on a card = the VRAM of procs
    that match a job pid, or, when none match, the card's measured use, capped at what the jobs hold."""
    res = {"threads": 0, "mem_mib": 0, "mem_unrealized_mib": 0, "gpu": {}, "gpu_unrealized": {}}
    vram_by_pid, used_by_card = {}, {}
    for g in (doc or {}).get("gpus") or []:
        used_by_card[g["uuid"]] = g.get("vram_used_mib") or 0
        for p in g.get("procs") or []:
            if p.get("pid"):
                vram_by_pid[(g["uuid"], p["pid"])] = vram_by_pid.get((g["uuid"], p["pid"]), 0) + (p.get("vram_mib") or 0)
    attributed = {}
    peaks = {u["unit"]: u.get("mem_peak_mib") for u in ((doc or {}).get("units") or []) + ((doc or {}).get("jobs") or [])
             if u.get("unit")}
    cpu_s = {u["unit"]: u.get("cpu_s") for u in ((doc or {}).get("units") or []) + ((doc or {}).get("jobs") or [])
             if u.get("unit")}
    unsettled = set()
    for r in hub.s.q("SELECT threads, mem_mib, mem_cur_mib, gpu_mib, gpu_uuid, pid, unit, started_at FROM jobs WHERE host=? "
                     "AND state IN ('running','stopping') AND adopted=0", (host,)):
        res["threads"] += thread_hold(r["threads"] or 0, cpu_s.get(r["unit"]), r["started_at"])
        res["mem_mib"] += r["mem_mib"] or 0
        res["mem_unrealized_mib"] += max(0, mem_hold_mib(r["mem_mib"] or 0, peaks.get(r["unit"]), r["started_at"])
                                         - (r["mem_cur_mib"] or 0))
        if r["gpu_uuid"] and r["gpu_mib"]:
            res["gpu"][r["gpu_uuid"]] = res["gpu"].get(r["gpu_uuid"], 0) + r["gpu_mib"]
            if not r["started_at"] or time.time() - epoch(r["started_at"]) < GPU_SETTLE_S:
                unsettled.add(r["gpu_uuid"])
            seen = vram_by_pid.get((r["gpu_uuid"], r["pid"]), 0) if r["pid"] else 0
            attributed[r["gpu_uuid"]] = attributed.get(r["gpu_uuid"], 0) + seen
    steady_map = hub.__dict__.setdefault("_gpu_steady", {})
    now_t = time.time()
    for key in [k for k in steady_map if k[0] == host and k[1] not in res["gpu"]]:
        steady_map.pop(key, None)
    for uuid, held in res["gpu"].items():
        realized = attributed.get(uuid) or min(held, used_by_card.get(uuid, 0))
        min_loaded = min(held, max(GPU_MIN_REALIZED_MIB, int(held * GPU_MIN_REALIZED_FRACTION)))
        steady_ok = False
        if realized >= min_loaded:
            st = steady_map.get((host, uuid))
            if not st or realized > st["mib"] * GPU_STEADY_CLIMB_RATIO:
                steady_map[(host, uuid)] = {"since": now_t, "mib": realized}
            else:
                steady_ok = (now_t - st["since"]) >= GPU_STEADY_S
        else:
            steady_map.pop((host, uuid), None)
        res["gpu_unrealized"][uuid] = max(0, gpu_hold_mib(held, realized, uuid not in unsettled, steady=steady_ok) - realized)
    return res


def pinned_cpus(doc, but=None):
    """The CPUs something is really running on, from the host's last probe (probe.pins): every sb job's processes,
    and anything else pinned that has used a twentieth of a CPU or more since it started. `but`: a unit to leave
    out (the job asking)."""
    taken = set()
    for p in (doc or {}).get("pins") or []:
        unit = p.get("unit") or ""
        if unit == but or not (unit.startswith("sb-job-") or (p.get("cpu") or 0) >= 5):
            continue
        taken.update(p.get("cpus") or [])
    for group in ((doc or {}).get("cpu") or {}).get("siblings") or []:  # the other thread of a core in use is not free
        if taken.intersection(group):
            taken.update(group)
    return taken


def disjoint_cpus(hub, host, nthreads, advised, want, doc=None):
    """The CPU set a job is pinned to: cpu-run's advice when none of it is held by another running sb job on the
    host, else the lowest free CPUs. cpu-run's dry run is an advisory snapshot that sees live load, not the hub's
    pins, so every 2-thread job it advised landed on CPUs 0,1 (the owner's affinity trap, 2026-11-02). When the
    host has too few free CPUs the advice stands: the inventory already found the threads."""
    taken = set()
    seen = {p.get("unit") for p in (doc or {}).get("pins") or []}
    for r in hub.s.q("SELECT cpus, unit FROM jobs WHERE host=? AND state IN ('running','stopping') AND cpus IS NOT NULL",
                     (host,)):
        if r["unit"] not in seen:  # a job the probe has seen is counted where it really is, not where it was told
            taken.update(json.loads(r["cpus"]) or [])
    # ... and whatever is really on a CPU, tracked or not: a GPU job records no CPUs and a command may pin itself
    # somewhere other than its label (owner, 2026-11-18: a job was advised onto the CPUs a chemistry run was using)
    taken |= pinned_cpus(doc)
    if advised and not taken.intersection(advised):
        return advised
    free = [c for c in range(nthreads or 0) if c not in taken]
    return free[:want] if len(free) >= want else advised


def budget_check(hub, cfg, job):
    """A project's running jobs against its budget in hosts.json ("budgets": {project|default: {...}})."""
    proj = job.get("project") or "-"
    b = cfg.get("budgets", {}).get(proj) or cfg.get("budgets", {}).get("default")
    if not b:
        return None
    use = {"threads": 0, "mem_gib": 0.0, "gpu_gib": 0.0, "jobs": 0}
    for r in hub.s.q("SELECT threads, mem_mib, gpu_mib FROM jobs WHERE project=? AND state IN ('running','stopping') "
                     "AND adopted=0 AND id<>?", (proj, job["id"])):
        use["threads"] += r["threads"] or 0
        use["mem_gib"] += (r["mem_mib"] or 0) / 1024
        use["gpu_gib"] += (r["gpu_mib"] or 0) / 1024
        use["jobs"] += 1
    ask = {"threads": job["threads"], "mem_gib": job["mem_mib"] / 1024, "gpu_gib": (job["gpu_mib"] or 0) / 1024, "jobs": 1}
    for k, cap in b.items():
        if use[k] + ask[k] > cap:
            return f"project {proj} budget: {k} {use[k]:g} used + {ask[k]:g} asked > {cap:g}"
    return None


TINY_HOURS = 1.0  # a 1-thread CPU job this short never waits on load (jobs.cuts_in)


OTHER_TIER = 99


def tier(cfg, project):
    """Owner 2026-11-19: "Prio work should be Atlas, Chemistry, Neuropedia, everything else" = the order of
    hosts.json jobs.priority_projects; 0 is first. Everything else ranks after the list."""
    order = cfg.get("jobs", {}).get("priority_projects") or []
    return order.index(project) if project in order else OTHER_TIER


def cuts_in(cfg, job):
    """Why a job goes ahead of the queue and past the thread gate, or None. Two kinds (owner, 2026-11-07):
    a priority project's job (hosts.json jobs.priority_projects; atlas-ops by default), and a tiny job from any
    project (1 thread, no GPU, at most TINY_HOURS). The thread gate counts live load, so a box oversubscribed by
    long runs held an hourly 1-CPU-second atlas capture for minutes each hour. Cutting in is graceful: nothing
    running is stopped, the kernel shares the CPUs, and memory, VRAM, HALT and budgets still apply."""
    if job.get("project") in (cfg.get("jobs", {}).get("priority_projects") or []):
        return "priority project"
    if (job.get("threads") or 0) <= 1 and not job.get("gpu_mib") and job.get("hours") is not None \
            and job["hours"] <= TINY_HOURS:
        return "tiny job"
    return None


def active_gpu_uuids(hub, h, cap, *, exclude_job_id=None):
    """Set of GPU UUIDs currently running compute on host `h` (both Switchboard-tracked jobs and live probe activity).

    Used by the per-host GPU co-scheduling guard (`max_active_gpus`, e.g., `devbox: max_active_gpus=1`) so
    two high-TDP GPUs on the same host (RTX 3090 + RTX PRO 6000 Blackwell) never hit simultaneous power/PCIe peak.
    """
    active = set()
    sql = "SELECT DISTINCT gpu_uuid FROM jobs WHERE host=? AND state IN ('running','stopping') AND gpu_uuid IS NOT NULL"
    args = [h["name"]]
    if exclude_job_id:
        sql += " AND id<>?"
        args.append(exclude_job_id)
    for r in hub.s.q(sql, args):
        if r.get("gpu_uuid"):
            active.add(r["gpu_uuid"])
    util_bar = int(h.get("gpu_busy_util_pct", 20))
    power_bar = float(h.get("gpu_busy_power_w", 120.0))
    vram_bar = int(h.get("gpu_busy_vram_mib", 512))
    for g in (cap or {}).get("gpus") or []:
        uuid = g.get("uuid")
        if not uuid:
            continue
        if (g.get("util") or 0) >= util_bar:
            active.add(uuid)
            continue
        if g.get("power_w") is not None and float(g["power_w"]) >= power_bar:
            active.add(uuid)
            continue
        for p in g.get("procs") or []:
            if (p.get("name") or "") in hosts.DESKTOP_COMMS:
                continue
            if (p.get("vram_mib") or 0) >= vram_bar:
                active.add(uuid)
                break
    return active


def place(hub, cfg, job, rows, board=False):
    """Choose (host, gpu) for a job from the latest inventory, or (None, None, why). A job that cuts in (cuts_in)
    still goes where there is room when some host has it, and only when none has does it take a full one."""
    h, gpu, why = _place(hub, cfg, job, rows, board, cut=False)
    if h or not cuts_in(cfg, job):
        return h, gpu, why
    h2, gpu2, why2 = _place(hub, cfg, job, rows, board, cut=True)
    return (h2, gpu2, None) if h2 else (None, None, why2)


def _place(hub, cfg, job, rows, board, cut):
    """One pass of place(); cut: skip the thread gate (live load and held threads).

    board: the gpu-workboard is in use. An interactive-lane job then reaches the board even when the inventory
    says every card is full, because the board's interactive lane can checkpoint a preemptible batch job to make
    room; the inventory alone would keep such a job queued forever behind the batch job (VR, 2026-11-02). The
    pick is provisional (job["board_only"] says why) and the board's lease decides the card."""
    over = budget_check(hub, cfg, job)
    if over:
        return None, None, over
    excl = job.get("exclude_hosts") or []
    if isinstance(excl, str):
        excl = json.loads(excl or "[]")
    excl_set = set(excl)
    min_cc = job.get("min_cc")
    strict_ram = bool(job.get("strict_ram"))
    candidates = [h for h in cfg["hosts"]
                  if (not job["host_pref"] or h["name"] == job["host_pref"]) and h["name"] not in excl_set]
    reasons = []
    # Ranked fallback slots so clean (non-display + reserve-clear RAM) always beats reserve-dipping or display GPUs.
    ram_fallback = None      # (h, card, ram_warn)
    disp_fallback = None     # (h, card, ram_warn)
    board_fallback = None    # (h, card, ram_warn, board_only_why)
    for h in candidates:
        if h["name"] in cfg.get("halted", ()):
            reasons.append(f"{h['name']}: HALT raised")
            continue
        row = rows.get(h["name"])
        if not row or not row["doc"]:
            reasons.append(f"{h['name']}: not probed yet")
            continue
        if not row["ok"]:
            reasons.append(f"{h['name']}: unreachable ({row['error']})")
            continue
        pressure = (getattr(hub, "_host_pressure", None) or {}).get(h["name"])
        if pressure and pressure.get("tripped") and tier(cfg, job.get("project")) != 0:
            reasons.append(f"{h['name']}: host pressure tripped ({pressure.get('reason') or 'low RAM/swap'})")
            continue
        doc = json.loads(row["doc"])
        cap = hosts.capacity(h, doc)
        held = reserved(hub, h["name"], doc)
        # Live load and MemAvailable already include what running jobs use, so a job's declared hold counts only as
        # far as it is not yet realized: threads = max(load, declared), memory and VRAM = declared minus measured.
        per_core = (cap["threads"] // cap["cores"]) if cap["cores"] else 1
        busy = max(int(round((cap["load"] or [0])[0] or 0)), held["threads"])
        free_threads = max(0, cap["threads"] - h["reserve"]["cores"] * per_core - busy)
        avail_mem = ((cap["ram_available_gib"] or 0) * 1024) - held["mem_unrealized_mib"]
        free_mem = max(0, avail_mem - h["reserve"]["ram_gib"] * 1024)
        if free_threads < job["threads"] and not cut:
            reasons.append(f"{h['name']}: {free_threads} threads free, need {job['threads']}")
            continue
        host_ram_warn = None
        if free_mem < job["mem_mib"]:
            short = f"{h['name']}: RAM {int(free_mem)} MiB free, need {job['mem_mib']}"
            # owner 2026-11-19: "atlas work must never be blocked by a lack of resources": the first-tier project
            # places anyway; its launch asks fleet-priority on that host to stop lower tiers until the RAM is there
            if not job["gpu_mib"] and tier(cfg, job.get("project")) == 0 and \
                    (cap["ram_available_gib"] or 0) * 1024 >= job["mem_mib"] * 0.25:
                job["ram_warn"] = "warning (fleet-priority frees RAM): " + short
                return h, None, None
            if not job["gpu_mib"]:
                reasons.append(short)
                continue
            # owner 2026-12-04 (updating 2026-11-08 rule): GPU jobs may still dip into the desktop reserve with a
            # warning, UNLESS (a) raw physical MemAvailable < job.mem_mib (hard OOM floor, except tier-0 Atlas >=25%),
            # or (b) --strict-ram is set. Even when allowed, prefer any other host with reserve-clear RAM first.
            if strict_ram:
                reasons.append(f"{h['name']}: RAM {int(free_mem)} MiB free (strict), need {job['mem_mib']}")
                continue
            if avail_mem < job["mem_mib"]:
                if tier(cfg, job.get("project")) == 0 and (cap["ram_available_gib"] or 0) * 1024 >= job["mem_mib"] * 0.25:
                    host_ram_warn = "warning (fleet-priority frees RAM): " + short
                else:
                    reasons.append(f"{h['name']}: physical RAM {int(max(0, avail_mem))} MiB available, need {job['mem_mib']}")
                    continue
            else:
                host_ram_warn = "warning: " + short
        if not job["gpu_mib"]:
            return h, None, None
        pin = job.get("gpu_pin")
        if pin and pin not in [g["uuid"] for g in cap["gpus"]]:
            reasons.append(f"{h['name']}: no card {pin}")
            continue
        # Per-host GPU co-scheduling guard (e.g. devbox max_active_gpus=1: never slam both GPUs simultaneously).
        max_active = h.get("max_active_gpus")
        active_cards = active_gpu_uuids(hub, h, cap, exclude_job_id=job.get("id")) if max_active else set()
        cosched_cap_hit = bool(max_active and len(active_cards) >= int(max_active))
        if cosched_cap_hit and pin and pin not in active_cards:
            reasons.append(
                f"{h['name']}: GPU co-scheduling guard (max_active_gpus={max_active}; "
                f"active={','.join(sorted(u[:12] for u in active_cards))})"
            )
            continue
        cc_ok = lambda g: not min_cc or (g.get("compute_cap") or 0) >= min_cc
        cosched_ok = lambda g: (not cosched_cap_hit) or (g["uuid"] in active_cards)
        cards = [g for g in cap["gpus"] if g["vram_free_mib"] is not None and (not pin or g["uuid"] == pin)
                 and cc_ok(g) and cosched_ok(g)
                 and g["vram_free_mib"] - held["gpu_unrealized"].get(g["uuid"], 0) >= job["gpu_mib"]]
        if cfg["jobs"]["display_gpu"] == "never":
            cards = [g for g in cards if not g["display"]]
        cards.sort(key=lambda g: -(g["vram_free_mib"] - held["gpu_unrealized"].get(g["uuid"], 0)))
        plain = [g for g in cards if not g["display"]]
        if plain and not host_ram_warn:
            return h, plain[0], None
        if plain and ram_fallback is None:
            ram_fallback = (h, plain[0], host_ram_warn)
        if cards and not plain and disp_fallback is None:
            disp_fallback = (h, cards[0], host_ram_warn)
        cc_note = f"sm>={min_cc} and " if min_cc else ""
        if cosched_cap_hit and not cards:
            why = (f"{h['name']}: GPU co-scheduling guard (max_active_gpus={max_active}; "
                   f"active={','.join(sorted(u[:12] for u in active_cards))})")
        else:
            why = f"{h['name']}: " + (f"card {pin} lacks" if pin else "no " + ("non-display " if cards else "") + "GPU with") \
                + f" {cc_note}{job['gpu_mib']} MiB free"
        if not plain:
            reasons.append(why)
        if board and (job.get("lane") == "interactive" or cuts_in(cfg, job) == "priority project") and board_fallback is None:
            pool = [g for g in cap["gpus"] if g["vram_free_mib"] is not None and (not pin or g["uuid"] == pin)
                    and cc_ok(g) and cosched_ok(g) and (cfg["jobs"]["display_gpu"] != "never" or not g["display"])]
            if pool:
                pool.sort(key=lambda g: (g["display"], -(g["vram_free_mib"] - held["gpu_unrealized"].get(g["uuid"], 0))))
                board_fallback = (h, pool[0], host_ram_warn, why)
    if ram_fallback:
        job["ram_warn"] = ram_fallback[2]
        return ram_fallback[0], ram_fallback[1], None
    if disp_fallback:
        job["ram_warn"] = disp_fallback[2]
        return disp_fallback[0], disp_fallback[1], None
    if board_fallback:
        job["ram_warn"] = board_fallback[2]
        job["board_only"] = board_fallback[3]
        return board_fallback[0], board_fallback[1], None
    return None, None, "; ".join(reasons) or "no host matches"


def _launch_script(cfg, h, doc, job, gpu):
    weight = cfg["jobs"]["slice_cpu_weight"] if h["desktop"] else 100
    rank = tier(cfg, job.get("project"))
    # owner 2026-11-19: priority work must not run below every desktop service; per-tier niceness and unit weight
    nice, unit_weight = {0: (0, 1000), 1: (4, 400), 2: (7, 200)}.get(rank, (10, weight))
    total = ((doc.get("memory") or {}).get("total_mib")) or 0
    high = max(1024, int(total - h["reserve"]["ram_gib"] * 1024)) if total else None
    desktop_io = ("IOReadBandwidthMax=/dev/nvme0n1 150M\nIOWriteBandwidthMax=/dev/nvme0n1 100M\n"
                  if h.get("desktop") and h.get("ssh") is None and os.path.exists("/dev/nvme0n1") else "")
    slice_text = f"[Unit]\nDescription={SLICE_DESCRIPTION}\n[Slice]\nCPUWeight={weight}\n" + desktop_io + (
        f"MemoryHigh={high}M\n" if high else "")
    slice_name = "switchboard-jobs.slice"
    if rank == 0:  # the first-tier project's own slice: it competes with app.slice as an equal, not at the jobs weight
        slice_name = "switchboard-priority.slice"
        slice_text = f"[Unit]\nDescription={SLICE_DESCRIPTION} (first-tier project)\n[Slice]\nCPUWeight=1000\n" + desktop_io
    desc = f"sb job {job['name']} ({job['project'] or '-'}/{job['agent']})"
    t = max(1, int(job.get("threads") or 1))
    env = ["-E", f"SB_JOB_ID={job['id']}", "-E", f"SB_AGENT={job['agent']}", "-E", f"SB_PROJECT={job['project'] or ''}",
           "-E", f"SB_HOST={h['name']}", "-E", "SB=" + os.path.join(SB_BIN, "sb"), "-E", "__SB_PATH__",
           "-E", f"OMP_NUM_THREADS={t}", "-E", f"OPENBLAS_NUM_THREADS={t}", "-E", f"MKL_NUM_THREADS={t}",
           "-E", f"NUMEXPR_NUM_THREADS={t}", "-E", f"RAYON_NUM_THREADS={t}"]
    if gpu:
        env += ["-E", f"CUDA_VISIBLE_DEVICES={gpu['uuid']}", "-E", f"SB_GPU={gpu['uuid']}"]
    if job.get("board_id"):
        env += ["-E", f"SB_WORKBOARD_JOB={job['board_id']}"]
    if job.get("launch_profile"):
        env += ["-E", f"SB_LAUNCH_PROFILE={job['launch_profile']}"]
    try:
        pinned_env = json.loads(job.get("env_json") or "{}")
    except ValueError:
        pinned_env = {}
    if isinstance(pinned_env, dict):
        for ek, ev in sorted(pinned_env.items()):
            env += ["-E", f"{ek}={ev}"]
    cpus = json.loads(job.get("cpus") or "null")
    argv = json.loads(job["argv"])
    if cpus:
        env += ["-p", "AllowedCPUs=" + ",".join(str(c) for c in cpus)]
        if not doc.get("cpuset"):  # this host does not enforce AllowedCPUs for user units: pin the command itself
            argv = ["taskset", "-c", ",".join(str(c) for c in cpus)] + argv
    run = ["systemd-run", "--user", "--unit", job["unit"].removesuffix(".service"), "--slice", slice_name,
           "--remain-after-exit", "--working-directory", job["cwd"], "-p", f"Description={desc}",
           "-p", f"CPUWeight={unit_weight}", "-p", f"MemoryMax={job['mem_mib']}M",
           "-p", f"RuntimeMaxSec={int(job['hours'] * 3600)}", "-p", "KillMode=control-group", "-p", f"Nice={nice}",
           "-p", 'ConditionPathExists=!$S/HALT'] + env + ["--"] + argv
    live = {'ConditionPathExists=!$S/HALT': '"ConditionPathExists=!$S/HALT"', "__SB_PATH__": '"PATH=$P"'}
    cmd = " ".join(live.get(a) or shlex.quote(a) for a in run)
    return "\n".join([
        "set -u",
        'S="${SB_STATE:-$HOME/.local/state/switchboard}"; D="${SB_SYSTEMD_USER_DIR:-$HOME/.config/systemd/user}"',
        'if [ -e "$S/HALT" ]; then echo "refused HALT"; exit 0; fi',
        # the unit's PATH: the user manager's (what a job got before), with sb's directory in front
        "P=" + shlex.quote(SB_BIN) + ':"$(systemctl --user show-environment 2>/dev/null | sed -n "s/^PATH=//p")"',
        '[ "$P" = ' + shlex.quote(SB_BIN + ":") + ' ] && P="$P/usr/local/bin:/usr/bin:/bin"',
        f"SLICE={shlex.quote(slice_text)}",
        'mkdir -p "$D"',
        f"SN={shlex.quote(slice_name)}",
        'if [ ! -e "$D/$SN" ] || [ "$(cat "$D/$SN")" != "$SLICE" ]; then',
        '  printf %s "$SLICE" > "$D/$SN" && systemctl --user daemon-reload && echo "slice written"',
        "fi",
    ] + ([
        # owner 2026-11-19: ask fleet-priority on this host to free the job's RAM from lower tiers for its first
        # 20 minutes (after that the job holds what it took, and MemAvailable no longer shows the need)
        'F="$HOME/.local/state/fleet-priority/demand"; mkdir -p "$F" && printf %s ' + shlex.quote(json.dumps({
            "tier": "atlas", "ram_gib": round(job["mem_mib"] / 1024, 1), "why": f"sb job {job['name']}"}))
        + f' | python3 -c "import json,sys,time; d=json.load(sys.stdin); d[\'until\']=time.time()+{min(int(job["hours"] * 3600), CPU_SETTLE_S)};'
        + f' print(json.dumps(d))" > "$F/sb-{job["id"]}.json" || true',
    ] if rank == 0 else []) + [
        # systemd-run resolves a relative command (./script.sh) against its own cwd, not --working-directory
        f"cd {shlex.quote(job['cwd'])} || {{ echo launch failed: no directory {shlex.quote(job['cwd'])}; exit 1; }}",
        f"{cmd} 2>&1 && echo launched",
        f"systemctl --user show -p ActiveState,SubState,Result,ConditionResult,MainPID,InvocationID -- {shlex.quote(job['unit'])}",
    ]) + "\n"


def _launch_one(hub, cfg, job, rows, avail, hostmap, launched):
    """Place one queued job and launch it, or leave it queued with the reason."""
    job["cpus"], job["placer"], job["board_only"], job["ram_warn"] = None, None, None, None
    if not job["gpu_mib"] and avail["cpu_run"]:
        advice, note = placers.cpu_advise(cfg, job, hostmap)
        if advice and (not job.get("host_pref") or advice["host"] == job["host_pref"]):
            pinned = dict(job, host_pref=advice["host"])
            h, gpu, why = place(hub, cfg, pinned, rows)
            if h:
                hdoc = json.loads(rows[h["name"]]["doc"])
                cap = hosts.capacity(h, hdoc)
                cpus = disjoint_cpus(hub, h["name"], cap["threads"], advice["cpus"], job["threads"], hdoc)
                job["cpus"], job["placer"] = json.dumps(cpus), "cpu-run"
            else:  # cpu-run and the inventory disagree: the inventory wins, without the pin
                h, gpu, why = place(hub, cfg, job, rows)
        else:
            h, gpu, why = place(hub, cfg, job, rows)
            if h and note:
                job["placer"] = "hub (" + note + ")"
    else:
        h, gpu, why = place(hub, cfg, job, rows, board=avail["gpu_workboard"] and job.get("adopted", 0) == 0)
    if not h:
        _set(hub, job["id"], reason=why)
        return
    if gpu and avail["gpu_workboard"] and job.get("adopted", 0) == 0:
        # Cross-host spill: if an unpinned GPU job is queued on another host's workboard and a different eligible host
        # now has immediate free VRAM + RAM, cancel the stale queued board entry and re-submit on the idle host.
        old_host_name = job.get("board_host")
        if (job.get("board_id") and old_host_name and old_host_name != h["name"]
                and not job.get("host_pref") and not job.get("gpu_pin") and not job.get("board_only")):
            old_h = next((x for x in cfg["hosts"] if x["name"] == old_host_name), None)
            if old_h:
                placers.wb_cancel(old_h, cfg, job["board_id"], f"spilled to idle host {h['name']}")
            job["board_id"], job["board_host"] = None, None
            _set(hub, job["id"], board_id=None, board_host=None)
        if not job.get("board_id"):
            # The inventory chooses a host; the board chooses the card at admission.
            # Pinning this snapshot's UUID strands queued work when another card frees up; only a card the
            # job asked for (--gpu-uuid) goes through, unchanged, and the board's lanes still admit it.
            bid, why = placers.wb_submit(h, cfg, job, job.get("gpu_pin"))
            if not bid and "no gpu-workboard on this host" in (why or "") and job["board_only"]:
                _set(hub, job["id"], reason=job["board_only"])  # the card is full and no board can make room
                return
            if not bid and "no gpu-workboard on this host" in (why or ""):
                job["placer"] = "hub (no gpu-workboard on host)"  # the board is not installed there: hub placement
            elif not bid:
                _set(hub, job["id"], reason=why)
                return
            else:
                job["board_id"], job["board_host"] = bid, h["name"]
                _set(hub, job["id"], board_id=bid, board_host=h["name"], placer="gpu-workboard")
        if job.get("board_id"):
            ok, assigned, why = placers.wb_acquire(h, cfg, job["board_id"])
            if not ok and BOARD_DEAD_RE.search(why or ""):
                # The queued board entry was reaped/cancelled (e.g. 5-min abandon while held by RAM guard) or belongs to
                # another host: drop the dead board_id and re-submit once now that placement cleared.
                job["board_id"], job["board_host"] = None, None
                _set(hub, job["id"], board_id=None, board_host=None)
                bid, sub_why = placers.wb_submit(h, cfg, job, job.get("gpu_pin"))
                if not bid:
                    _set(hub, job["id"], reason=sub_why or why)
                    return
                job["board_id"], job["board_host"] = bid, h["name"]
                _set(hub, job["id"], board_id=bid, board_host=h["name"], placer="gpu-workboard")
                ok, assigned, why = placers.wb_acquire(h, cfg, bid)
            if not ok:
                _set(hub, job["id"], reason=why)
                return
            if job.get("gpu_pin") and assigned != job["gpu_pin"]:
                # fail closed: a pinned job never runs on a substitute card, and is not retried
                why = f"board assigned {assigned}, not the pinned card {job['gpu_pin']}: not started"
                placers.wb_finish(h, cfg, job["board_id"], "released", why)
                _set(hub, job["id"], state="failed", reason=why, finished_at=now(), collect=1)
                return
            max_active = h.get("max_active_gpus")
            if max_active:
                cap_chk = hosts.capacity(h, json.loads(rows[h["name"]]["doc"]))
                act_now = active_gpu_uuids(hub, h, cap_chk, exclude_job_id=job.get("id"))
                if len(act_now) >= int(max_active) and assigned not in act_now:
                    why = (f"{h['name']}: GPU co-scheduling guard blocked board assignment {assigned[:12]} "
                           f"(max_active_gpus={max_active}; active={','.join(sorted(u[:12] for u in act_now))})")
                    placers.wb_finish(h, cfg, job["board_id"], "released", why)
                    _set(hub, job["id"], board_id=None, board_host=None, reason=why)
                    return
            if assigned != gpu["uuid"]:  # the lease decides the card, CUDA_VISIBLE_DEVICES and the hold
                cap = hosts.capacity(h, json.loads(rows[h["name"]]["doc"]))
                gpu = next((g for g in cap["gpus"] if g["uuid"] == assigned), {**gpu, "uuid": assigned})
            job["placer"] = "gpu-workboard"
    doc = json.loads(rows[h["name"]]["doc"])
    _set(hub, job["id"], host=h["name"], gpu_uuid=gpu["uuid"] if gpu else None, state="running",
         started_at=now(), last_seen=now(), reason=job.get("ram_warn"), cpus=job["cpus"],
         placer=job["placer"] or "hub")  # held from now so a parallel launch does not double-book
    rc, out, err = hosts.run_on(h, _launch_script(cfg, h, doc, job, gpu), timeout=60)
    props = dict(l.split("=", 1) for l in out.splitlines() if "=" in l and not l.startswith("Running as unit"))
    # only a unit that systemd-run created can be refused by its HALT condition: `systemctl show` on a unit that
    # does not exist also answers ConditionResult=no, which used to turn every failed launch into a false HALT
    started = "launched" in out.splitlines()
    if "refused HALT" in out or (started and props.get("ConditionResult") == "no"):
        _set(hub, job["id"], state="refused", reason="HALT was raised on the host", finished_at=now(), collect=1)
    elif rc != 0 or not started:
        msg = [l for l in (err + "\n" + out).splitlines()
               if l.strip() and "=" not in l and l != "slice written"][-1:] or ["launch failed"]
        _set(hub, job["id"], state="failed", reason=f"launch failed: {msg[0][:300]}", finished_at=now(), collect=1)
    else:
        pid = int(props["MainPID"]) if props.get("MainPID", "0").isdigit() and props["MainPID"] != "0" else None
        _set(hub, job["id"], pid=pid, invocation=props.get("InvocationID") or None)
        if job.get("board_id"):
            placers.wb_start(h, cfg, job["board_id"], job["unit"], pid)
        launched.append(job["id"])
        if int(job.get("liveness_check_s") or 0) > 0 and not getattr(hub, "_no_liveness_timer", False):
            _schedule_liveness_check(hub, cfg, h, job)
    if job.get("board_id") and hub.s.one("SELECT state FROM jobs WHERE id=?", (job["id"],))["state"] in FINAL:
        placers.wb_finish(h, cfg, job["board_id"], "released", "did not start")


def _check_post_spawn_liveness(hub, cfg, h, job_id, *, run_on_fn=None):
    """Automatic T+15s post-spawn liveness & exit-0 check: immediately flags instant crashes & frees idle GPUs."""
    j = hub.s.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not j or j["state"] in FINAL:
        return None
    runner = run_on_fn or hosts.run_on
    unit_q = shlex.quote(j["unit"])
    script = (
        f"systemctl --user show -p ActiveState,SubState,Result,ExecMainStatus,MainPID -- {unit_q}\n"
        f"echo ___JOURNAL_TAIL___\n"
        f"journalctl --user -u {unit_q} -n 12 --no-pager -o cat 2>/dev/null || true\n"
    )
    try:
        rc, out, _err = runner(h, script, timeout=20)
    except Exception:
        return None
    if rc != 0 and not out:
        return None
    head, _, tail = out.partition("___JOURNAL_TAIL___")
    props = dict(l.split("=", 1) for l in head.splitlines() if "=" in l)
    active = props.get("ActiveState", "")
    sub = props.get("SubState", "")
    result = props.get("Result", "")
    ex_raw = props.get("ExecMainStatus", "")
    ex_code = int(ex_raw) if ex_raw.lstrip("-").isdigit() else None
    live_s = int(j.get("liveness_check_s") or 15)
    ts = now()

    if active in ("active", "activating", "reloading") and sub != "exited":
        _set(hub, job_id, liveness_status="alive", last_seen=ts)
        return {"job_id": job_id, "liveness_status": "alive", "active": active, "sub": sub}

    if result == "success" and (ex_code in (0, None)):
        _set(hub, job_id, liveness_status="exited_ok", state="finished", exit_code=0,
             finished_at=ts, last_seen=ts, collect=1)
        if j.get("board_id"):
            try:
                placers.wb_finish(h, cfg, j["board_id"], "completed", f"exited 0 within {live_s}s liveness check")
            except Exception:
                pass
        return {"job_id": job_id, "liveness_status": "exited_ok", "exit_code": 0}

    # Silent instant crash detected! Immediately mark failed, free GPU lease, and alert owning agent/lead.
    reason = f"{live_s}s liveness check: instant crash ({result or active or 'exited'}, exit={ex_code})"
    _set(hub, job_id, liveness_status="instant_crash", state="failed", exit_code=ex_code,
         reason=reason, finished_at=ts, last_seen=ts, collect=1)
    if j.get("board_id"):
        try:
            placers.wb_finish(h, cfg, j["board_id"], "failed", reason)
        except Exception:
            pass
    tail_lines = [ln.strip() for ln in tail.splitlines() if ln.strip()][-6:]
    tail_s = " | ".join(tail_lines)[:260]
    prof_s = f" profile={j['launch_profile']}" if j.get("launch_profile") else ""
    msg = (
        f"[INSTANT_CRASH_{live_s}S] {j['id']} {j['name']} on {h['name']}{prof_s}: "
        f"died within {live_s}s ({result or active}, exit={ex_code}); GPU/slot released immediately."
        + (f" Tail: {tail_s}" if tail_s else "")
    )
    targets = []
    if j.get("agent") and j["agent"] not in ("owner", "system"):
        targets.append(j["agent"])
    if j.get("project") and hasattr(hub, "lead_of"):
        try:
            ld = hub.lead_of(j["project"])
            if ld and ld not in targets:
                targets.append(ld)
        except Exception:
            pass
    for aid in targets:
        try:
            hub.s.enqueue(aid, msg, frm="system", idem=f"liveness-crash:{job_id}:{aid}")
        except Exception:
            pass
    return {"job_id": job_id, "liveness_status": "instant_crash", "exit_code": ex_code, "reason": reason, "tail": tail_s}


def _schedule_liveness_check(hub, cfg, h, job):
    delay = max(1, min(int(job.get("liveness_check_s") or 15), 120))
    t = threading.Timer(delay, _check_post_spawn_liveness, args=(hub, cfg, h, job["id"]))
    t.daemon = True
    t.name = f"sb-live-{job['id']}"
    t.start()


def launch_queued(hub, cfg=None, only=None):
    """Place and launch queued jobs, oldest first. Nothing launches on a host while a HALT covers it."""
    cfg = cfg or hosts.load_config()
    halted = hosts.halted_hosts(hub, cfg)
    if halted and not [h for h in cfg["hosts"] if h["name"] not in halted]:
        return []
    cfg = {**cfg, "halted": halted}
    rows = {r["name"]: r for r in hub.s.q("SELECT * FROM hosts")}
    q = "SELECT * FROM jobs WHERE state='queued'" + (" AND id=?" if only else "") + " ORDER BY created_at"
    launched = []
    avail = placers.available(cfg)
    hostmap = placers.cpu_run_hostmap(cfg)
    queue = [dict(r) for r in hub.s.q(q, (only,) if only else ())]
    # priority projects in owner order (atlas-ops, chemistry, neuropedia), then tiny jobs, then oldest first
    queue.sort(key=lambda r: (tier(cfg, r.get("project")), cuts_in(cfg, r) is None, r["created_at"]))
    for snapshot in [r["id"] for r in queue]:
        with _launching_lock:  # the tick and sb run both land here; one job has one launcher at a time
            if snapshot in _launching:
                continue
            _launching.add(snapshot)
        try:
            # read the row again here: this loop runs ssh per job, so a row read at the top is stale by now, and a
            # stale board_id None submitted the job twice, leaving a lease nobody acquires at the head of the board
            row = hub.s.one("SELECT * FROM jobs WHERE id=?", (snapshot,))
            if row and row["state"] == "queued":
                from . import inbox
                hold = inbox.dispatch_paused(hub.s, project=row.get("project"), agent=row.get("agent"))
                if hold:
                    _set(hub, row["id"], reason=f"dispatch paused awaiting human attestation {hold['id']}")
                    continue
                _launch_one(hub, cfg, dict(row), rows, avail, hostmap, launched)
        finally:
            with _launching_lock:
                _launching.discard(snapshot)
    return launched


# ---------- tracking ----------
def _final_from(unit, job):
    if unit.get("condition") == "no":
        return "refused", "HALT was raised on the host"
    if job["state"] == "stopping":
        return "stopped", f"stopped by {job.get('stopped_by') or 'owner'}"
    result = unit.get("result") or ""
    if result == "success":
        return "finished", None
    if result == "timeout":
        return "failed", f"ran past --hours {job['hours']}"
    if result == "oom-kill":
        return "failed", f"out of memory (MemoryMax {job['mem_mib']} MiB)"
    return "failed", f"{result or 'failed'}" + (f", exit {unit['exit']}" if unit.get("exit") is not None else "")


def reconcile(hub):
    """Update every open job from the latest probe document of its host."""
    rows = {r["name"]: r for r in hub.s.q("SELECT * FROM hosts")}
    for job in [dict(r) for r in hub.s.q("SELECT * FROM jobs WHERE state IN ('running','stopping')")]:
        row = rows.get(job["host"])
        if not row or not row["doc"] or not row["ok"]:
            continue  # unreachable host: the job keeps its state; the fleet view shows the host down
        doc = json.loads(row["doc"])
        if epoch(row["probed_at"]) < epoch(job["started_at"] or job["created_at"]):
            continue  # this document predates the launch
        units = {u["unit"]: u for u in (doc.get("units") or []) + (doc.get("jobs") or []) if u.get("unit")}
        u = units.get(job["unit"])
        ts = now()
        if u is None:
            if job.get("board_id") and job["state"] != "stopping":
                b = placers.wb_job_status(hosts.load_config(), job["board_id"])
                if b and b.get("status") == "preempted":
                    _set(hub, job["id"], state="preempted", finished_at=ts,
                         reason="checkpoint preemption by the GPU workboard" + (f": {b.get('reason')}" if b.get("reason") else "")
                                + "; `sb run` it again to resume")
                    continue
            if job["state"] == "stopping":
                _set(hub, job["id"], state="stopped", reason=f"stopped by {job.get('stopped_by') or 'owner'}",
                     finished_at=ts)
            elif job["adopted"]:
                _set(hub, job["id"], state="finished", reason="unit left", finished_at=ts)
            elif time.time() - epoch(job["last_seen"] or job["started_at"] or ts) > LOST_AFTER_S:
                _set(hub, job["id"], state="lost", reason="unit disappeared without a result", finished_at=ts)
            continue
        upd = {"last_seen": ts, "pid": u.get("pid"), "cpu_s": u.get("cpu_s"), "mem_cur_mib": u.get("mem_mib"),
               "invocation": u.get("invocation") or job.get("invocation")}
        if u.get("active") in ("active", "activating", "reloading") and u.get("sub") != "exited":
            if not job["started_at"]:
                upd["started_at"] = ts
            _set(hub, job["id"], **upd)
            continue
        if job["adopted"]:
            _set(hub, job["id"], state="finished", reason=f"unit {u.get('active')}", finished_at=ts, **upd)
            continue
        state, reason = _final_from(u, job)
        if job.get("board_id") and state == "failed" and (u.get("result") or "") in ("signal", "exit-code"):
            b = placers.wb_job_status(hosts.load_config(), job["board_id"])
            if b and b.get("status") == "preempted":
                state, reason = "preempted", ("checkpoint preemption by the GPU workboard; `sb run` it again to resume")
        _set(hub, job["id"], state=state, reason=reason, exit_code=u.get("exit"), finished_at=ts, collect=1, **upd)


def heartbeat(hub, cfg=None):
    """Renew the workboard lease of every running GPU job, with the VRAM the probe saw for its pid."""
    rows = [dict(r) for r in hub.s.q("SELECT id, host, pid, board_id FROM jobs WHERE state='running' AND board_id IS NOT NULL")]
    if not rows:
        return
    cfg = cfg or hosts.load_config()
    docs = {r["name"]: json.loads(r["doc"]) for r in hub.s.q("SELECT name, doc FROM hosts WHERE doc IS NOT NULL")}
    for j in rows:
        try:
            h = hosts.host(cfg, j["host"])
        except LookupError:
            continue
        seen = None
        for g in (docs.get(j["host"]) or {}).get("gpus") or []:
            for p in g.get("procs") or []:
                if j["pid"] and p.get("pid") == j["pid"]:
                    seen = (seen or 0) + (p.get("vram_mib") or 0)
        placers.wb_heartbeat(h, cfg, j["board_id"], j["pid"], seen)


def collect(hub, cfg=None):
    """Remove finished transient units (remain-after-exit kept them for us to read) and close workboard leases."""
    todo = [dict(r) for r in hub.s.q("SELECT id, host, unit, board_id, state, reason FROM jobs WHERE collect=1 AND adopted=0 "
                                     "AND host IS NOT NULL")]
    if not todo:
        return
    cfg = cfg or hosts.load_config()
    by_host = {}
    for j in todo:
        by_host.setdefault(j["host"], []).append(j)
    for name, js in by_host.items():
        try:
            h = hosts.host(cfg, name)
        except LookupError:
            for j in js:
                _set(hub, j["id"], collect=0)
            continue
        # a finished remain-after-exit unit leaves on stop; a failed one leaves on reset-failed; remove any runtime-extend drop-in dir
        script = "\n".join(
            (f"systemctl --user reset-failed -- {shlex.quote(j['unit'])} 2>/dev/null; "
             if j["state"] in ("failed", "lost", "refused", "preempted") else
             f"systemctl --user stop -- {shlex.quote(j['unit'])} 2>/dev/null; ")
            + f"rm -rf \"/run/user/$(id -u)/systemd/transient/{j['unit']}.d\" 2>/dev/null || true; "
            + f"echo done {j['id']}"
            for j in js
        ) + "\n"
        rc, out, err = hosts.run_on(h, script, timeout=60)
        for j in js:
            if f"done {j['id']}" in out:
                _set(hub, j["id"], collect=0)
                if j.get("board_id") and j["state"] != "preempted":
                    outcome = {"finished": "completed", "stopped": "released", "refused": "released"}.get(j["state"], "failed")
                    placers.wb_finish(h, cfg, j["board_id"], outcome, f"{j['state']}: {j.get('reason') or ''}")


def tick(hub):
    reconcile(hub)
    try:
        from . import autopilot
        autopilot.archive_completed_jobs(hub)  # archive logs + SHA-256 artifacts BEFORE collect() removes units
    except Exception:
        pass
    launch_queued(hub)
    heartbeat(hub)
    collect(hub)


def placers_view(hub, cfg):
    """Which backends are present, and the workboard's cards and open leases for the Fleet panel."""
    avail = placers.available(cfg)
    v = {"gpu_workboard": bool(avail["gpu_workboard"]), "cpu_run": bool(avail["cpu_run"])}
    if avail["gpu_workboard"]:
        cache = getattr(hub, "_wb_cache", None)
        if not cache or time.time() - cache[0] > hosts.PROBE_S:
            cache = (time.time(), placers.wb_status(cfg))
            hub._wb_cache = cache
        v["workboard"] = cache[1]
    return v


# ---------- stop, adopt, views ----------
def stop(hub, jid, who, reason=""):
    blen = len(str(reason or "").encode("utf-8"))
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, who, "jobs", byte_len=blen)
        job = _row(hub, jid)
        if job["state"] in FINAL:
            raise ValueError(f"{jid} is already {job['state']}")
        if job["state"] == "queued":
            _set(hub, jid, state="stopped", reason=f"stopped by {who} before it was placed", finished_at=now(), stopped_by=who)
            was_queued = True
        else:
            was_queued = False
    if was_queued:
        if job.get("board_id"):
            try:
                cfg = hosts.load_config()
                placers.wb_cancel(hosts.host(cfg, job["host_pref"]) if job.get("host_pref") else
                                  next(h for h in cfg["hosts"] if h["ssh"] is None), cfg, job["board_id"], f"stopped by {who}")
            except (LookupError, StopIteration):
                pass
        return view(_row(hub, jid))
    cfg = hosts.load_config()
    h = hosts.host(cfg, job["host"])
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, who, "jobs", byte_len=blen)
        _set(hub, jid, state="stopping", stopped_by=who, reason=reason or None)
    rc, out, err = hosts.run_on(h, f"systemctl --user stop -- {shlex.quote(job['unit'])} && echo stopped\n", timeout=90)
    if "stopped" in out:
        _set(hub, jid, state="stopped", reason=f"stopped by {who}" + (f": {reason}" if reason else ""),
             finished_at=now(), collect=0 if job["adopted"] else 1)
    else:
        _set(hub, jid, reason=f"stop requested by {who}; host said: {(err or out).strip()[-200:]}")
    return view(_row(hub, jid))


def extend(hub, jid, add_minutes, *, actor="owner", reason="", max_total_hours=72.0, record_grace=True):
    """Sanctioned live runtime extension for a running transient sb job via systemd drop-in + daemon-reload.

    Never restarts or signals the running MainPID; updates both systemd RuntimeMaxSec and `jobs.hours` atomically
    and preserves original `init_hours` in autopilot grace tracking.
    """
    try:
        mins = float(add_minutes)
    except (TypeError, ValueError):
        raise ValueError("minutes must be a positive number")
    if not math.isfinite(mins) or mins <= 0 or mins > 720:
        raise ValueError("minutes must be finite and between 0 and 720 (12h per extend)")
    blen = len(str(reason or "").encode("utf-8"))
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, actor, "jobs", byte_len=blen)
        job = _row(hub, jid)
        if job["state"] != "running":
            raise ValueError(f"{jid} is {job['state']}, not running")
        if job.get("adopted"):
            raise ValueError(f"{jid} is adopted; Switchboard does not mutate external unit limits")
        if not job.get("host") or not job.get("unit"):
            raise ValueError(f"{jid} has no host/unit assigned")
        if not UNIT_RE.match(job["unit"]):
            raise ValueError(f"invalid unit name {job['unit']!r}")
        if actor and actor not in ("owner", "system", "autopilot"):
            ag = hub.s.agent(actor)
            if ag and ag.get("project") and ag["project"] != job.get("project"):
                from . import barrier
                if not barrier.unlimited(ag["project"]):
                    raise PermissionError(f"{actor} on project {ag['project']} cannot extend job {jid} on {job.get('project')}")

    old_hours = float(job.get("hours") or DEFAULT_HOURS)
    add_s = max(60, int(round(mins * 60.0)))
    old_s = max(60, int(round(old_hours * 3600.0)))
    new_s = old_s + add_s
    new_hours = round(new_s / 3600.0, 4)
    if new_hours > float(max_total_hours):
        raise ValueError(f"extended runtime {new_hours:g}h exceeds max_total_hours ({max_total_hours:g}h)")

    cfg = hosts.load_config()
    h = hosts.host(cfg, job["host"])
    unit_q = shlex.quote(job["unit"])
    script = "\n".join([
        "set -eu",
        f"UNIT={unit_q}",
        'ACTIVE=$(systemctl --user show -p ActiveState --value -- "$UNIT")',
        'if [ "$ACTIVE" != "active" ] && [ "$ACTIVE" != "activating" ]; then',
        '  echo "ERROR: unit $UNIT is $ACTIVE"; exit 1',
        "fi",
        'FP=$(systemctl --user show -p FragmentPath --value -- "$UNIT")',
        'case "$FP" in',
        '  /run/user/*.service|/home/*/.config/systemd/user/*.service|/tmp/*.service) ;;',
        '  *) echo "ERROR: unexpected FragmentPath $FP"; exit 1 ;;',
        "esac",
        'mkdir -p "${FP}.d"',
        'TMP="${FP}.d/.99-sb-extend.conf.tmp.$$"',
        f'printf "[Service]\\nRuntimeMaxSec=%s\\n" {new_s} > "$TMP"',
        'mv -f "$TMP" "${FP}.d/99-sb-extend.conf"',
        "systemctl --user daemon-reload",
        'systemctl --user show -p ActiveState,SubState,MainPID,RuntimeMaxUSec -- "$UNIT"',
        f'echo "extended {new_s}"',
    ]) + "\n"
    rc, out, err = hosts.run_on(h, script, timeout=45)
    if rc != 0 or f"extended {new_s}" not in out:
        raise RuntimeError(f"live RuntimeMaxSec extend failed on {job['host']} (rc={rc}): {(err or out).strip()[-300:]}")
    props = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)

    if record_grace:
        try:
            from . import autopilot
            autopilot.record_manual_extension(hub.s, job, old_hours, new_hours, round(add_s / 60.0, 2),
                                              actor=actor, reason=reason)
        except Exception:
            pass

    _set(hub, jid, hours=new_hours)
    note = (f"extended job {jid} ({job['name']} on {job['host']}) by +{round(add_s / 60.0, 2):g}m "
            f"({old_hours:g}h -> {new_hours:g}h, RuntimeMaxSec={new_s}s, {props.get('RuntimeMaxUSec') or ''}) "
            f"by {actor}" + (f": {reason}" if reason else ""))
    hub.s.event(job.get("agent") if job.get("agent") not in ("owner", "system") else None, "system", note)
    return {
        "ok": True,
        "job": view(_row(hub, jid)),
        "old_hours": old_hours,
        "new_hours": new_hours,
        "added_minutes": round(add_s / 60.0, 2),
        "runtime_max_sec": new_s,
        "unit_props": props,
    }


def adopt(hub, b):
    """Bring an existing unit (or the unit of a pid) under tracking, without relaunching it."""
    actor = b.get("from") or b.get("agent")
    collar.check_egress(hub, actor, "jobs", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
    name = (b.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise ValueError("--name: letters, digits, . _ - up to 40 characters")
    cfg = hosts.load_config()
    hname = b.get("host") or next(h["name"] for h in cfg["hosts"] if h["ssh"] is None)
    h = hosts.host(cfg, hname)
    unit, pid = (b.get("unit") or "").strip(), b.get("pid")
    if pid is not None:
        rc, out, err = hosts.run_on(h, f"cat /proc/{int(pid)}/cgroup 2>/dev/null\n", timeout=20)
        hits = re.findall(r"/([^/]+\.(?:service|scope))(?:/|$)", out)
        if not hits:
            raise ValueError(f"pid {pid} on {hname} is not inside a systemd unit; adopt takes a unit name")
        unit = hits[-1]
    if not unit.endswith((".service", ".scope")):
        unit += ".service"
    if not UNIT_RE.match(unit):
        raise ValueError("unit: a systemd unit name")
    rc, out, err = hosts.run_on(h, "systemctl --user show -p ActiveState,SubState,MainPID,InvocationID,ActiveEnterTimestamp "
                                   f"-- {shlex.quote(unit)}\n", timeout=20)
    props = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
    if props.get("ActiveState") not in ("active", "activating"):
        raise ValueError(f"{unit} on {hname} is {props.get('ActiveState') or 'unknown'}, not running")
    with collar._COLLAR_LOCK:
        collar.check_egress(hub, actor, "jobs", byte_len=len(json.dumps(b or {}, default=str).encode("utf-8")))
        with hub.s.tx():
            if hub.s.one("SELECT id FROM jobs WHERE host=? AND unit=? AND state IN ('running','stopping')", (hname, unit)):
                raise ValueError(f"{unit} on {hname} is already tracked")
            jid = new_id("job")
            ts = now()
            hub.s.x("INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,state,reason,"
                    "adopted,pid,invocation,created_at,started_at,last_seen) VALUES(?,?,?,?,?,?,NULL,'[]',?,?,?,NULL,'running',"
                    "'adopted: watched, never halted',1,?,?,?,?,?)",
                    (jid, name, b.get("project"), b.get("agent") or "owner", hname, unit, int(b.get("threads") or 0),
                     int(b.get("mem_mib") or 0), int(b["gpu_mib"]) if b.get("gpu_mib") else None,
                     int(props["MainPID"]) if props.get("MainPID", "0").isdigit() and props["MainPID"] != "0" else None,
                     props.get("InvocationID") or None, ts, ts, ts))
    return view(_row(hub, jid))


def list_jobs(hub, include_all=False, project=None, host=None, agent=None, limit=200):
    q, args = "SELECT * FROM jobs", []
    conds = [] if include_all else ["state IN ('queued','running','stopping')"]
    for col, val in (("project", project), ("host", host), ("agent", agent)):
        if val:
            conds.append(f"{col}=?")
            args.append(val)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY (state IN ('queued','running','stopping')) DESC, created_at DESC LIMIT ?"
    args.append(limit)
    return {"jobs": _seen(hub, [view(dict(r)) for r in hub.s.q(q, tuple(args))])}


def _seen(hub, views):
    """Add to each running job the CPUs its processes are really on (the host's last probe), which is not always
    where it was told to run: a command can pin itself elsewhere."""
    docs = {}
    for v in views:
        if v.get("state") != "running" or not v.get("host") or not v.get("unit"):
            continue
        if v["host"] not in docs:
            r = hub.s.one("SELECT doc FROM hosts WHERE name=?", (v["host"],))
            docs[v["host"]] = json.loads(r["doc"]) if r and r["doc"] else {}
        pin = next((p for p in docs[v["host"]].get("pins") or [] if p.get("unit") == v["unit"]), None)
        v["cpus_seen"] = pin["cpus"] if pin else None
        v["cpus_enforced"] = bool(docs[v["host"]].get("cpuset")) if v.get("cpus") else None
    return views


def show(hub, jid, log_lines=40):
    job = _row(hub, jid)
    v = view(job)
    if job["host"] and job["unit"] and log_lines:
        try:
            h = hosts.host(hosts.load_config(), job["host"])
            rc, out, err = hosts.run_on(h, f"journalctl --user -u {shlex.quote(job['unit'])} -n {int(log_lines)} "
                                           "--no-pager -o short-iso 2>/dev/null || true\n", timeout=30)
            v["log"] = out[-20000:]
        except LookupError:
            v["log"] = f"(host {job['host']} is no longer in the hosts file)"
    return v


def for_host(hub, name):
    return [view(dict(r)) for r in hub.s.q("SELECT * FROM jobs WHERE host=? AND state IN ('queued','running','stopping')"
                                            " ORDER BY created_at", (name,))]


def unplaced(hub):
    """Queued jobs no host has taken yet: for_host never returns them, and the Fleet panel still has to show and stop them."""
    return [view(dict(r)) for r in hub.s.q("SELECT * FROM jobs WHERE host IS NULL AND state='queued' ORDER BY created_at")]


def terminal_pids(hub):
    """pid -> agent id for every agent terminal the hub runs or observes on this machine."""
    out = {}
    try:
        for aid, t in list(getattr(hub.t, "terms", {}).items()):
            for key in ("pid", "holder_pid"):
                p = (getattr(t, "state", None) or {}).get(key)
                if p:
                    out[int(p)] = aid
    except Exception:  # noqa: BLE001 - attribution is best effort
        pass
    try:
        from . import discovery
        panes = {p["target"]: p for p in discovery.tmux_panes()}
        for a in hub.s.agents():
            p = panes.get(a.get("pane") or "")
            if p:
                for pid in p["pids"]:
                    out.setdefault(int(pid), a["id"])
    except Exception:  # noqa: BLE001
        pass
    return out
