"""Owner-toggleable Vast.ai 6-slot chaining manager (owner directive, 2026-11-28).

Maintains up to `max_slots` (default 6) active Vast.ai instances driven deterministically from Switchboard's
canonical per-project queue (`sb queue --pool vast`), with strict financial and anti-orphan safety rails:
  - Owner-toggleable ON/OFF switch (`enabled`, persisted in SQLite settings['vast_chainer']).
  - Demand-only by default (`warm_standby=False`): NEVER rents paid VMs when 0 runnable `pool='vast'` items exist.
  - Strictly paces every `vastai` CLI call >= 6.5s apart (avoids HTTP 429 rate-limit bans).
  - Hard credit floor (`min_credit_usd`), per-slot and total $/hr caps, per-slot hard TTL, and `sb halt` respect.
  - Exclusive atomic slot ownership (`vast_slots` table + unique per-attempt label `sb-vast-s<slot>-<nonce>`):
    NEVER modifies or destroys pre-existing external Vast instances not created by this manager, while counting
    them toward the `max_slots` cap so total rented VMs never exceed 6.
  - Back-to-back chaining on live compatible instances: when a task finishes, immediately claims the next
    compatible runnable `pool='vast'` task on that warm VM; destroys the VM automatically after `idle_teardown_s`
    if no compatible work is waiting (or immediately on HALT / credit floor / TTL / owner OFF).
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid

from . import hosts, queues
from .store import STATE, epoch, iso_from_epoch, now, private_dir

PACE_S = 6.5  # Vast.ai returns HTTP 429 on calls closer than ~6s
LABEL_PREFIX = "sb-vast-"
LABEL_RE = re.compile(r"^sb-vast-s(\d+)-([0-9a-f]{6,12})$")
DEFAULT_IMAGE = "nvidia/cuda:12.4.1-devel-ubuntu22.04"

# Owner-chooseable GPU presets (default: 1x RTX PRO 6000 S/WS 96GB per 2026-11-28 directive)
GPU_PRESETS = {
    "rtxp6k": "gpu_name in [RTX_PRO_6000_S,RTX_PRO_6000_WS] num_gpus=1 gpu_ram>=90 reliability>=0.97 rentable=true rented=false",
    "rtxp6k-2x": "gpu_name in [RTX_PRO_6000_S,RTX_PRO_6000_WS] num_gpus=2 gpu_ram>=90 reliability>=0.97 rentable=true rented=false",
    "rtxp6k-4x": "gpu_name in [RTX_PRO_6000_S,RTX_PRO_6000_WS] num_gpus=4 gpu_ram>=90 reliability>=0.97 rentable=true rented=false",
    "gb10": "gpu_name=GB10 num_gpus=1 reliability>=0.97 rentable=true rented=false",
    "rtx5090": "gpu_name=RTX_5090 num_gpus=1 reliability>=0.97 rentable=true rented=false",
    "rtx4090": "gpu_name=RTX_4090 num_gpus=1 reliability>=0.97 rentable=true rented=false",
    "any24": "rentable=true rented=false verified=true reliability>=0.97 inet_down>=200 gpu_ram>=24 num_gpus=1",
}

DEFAULTS = {
    "enabled": False,
    "max_slots": 6,
    "warm_standby": False,
    "min_credit_usd": 5.0,
    "max_dph_per_slot": 2.00,
    "max_total_dph": 10.00,
    "gpu_preset": "rtxp6k",
    "default_gpu_query": GPU_PRESETS["rtxp6k"],
    "default_image": DEFAULT_IMAGE,
    "default_disk_gb": 120,
    "hard_ttl_min": 180,
    "idle_teardown_s": 0,  # ZERO-IDLE KILL RULE: immediately destroy any idle slot when no compatible vast job is queued
    "boot_timeout_s": 600,
    "projects": [],  # empty = all projects with pool='vast' items
    "notify_agent": "",
    "external_orphan_min": 15,       # alert if live external Vast VM has 0 matching local sb jobs for this many min
    "external_orphan_min_dph": 1.0,  # $/hr threshold for orphan alert (idle <5% GPU VMs alert at any >$0/hr)
    "external_max_idle_min": 0,      # optional cap (>0 = auto-destroy orphaned idle <5% GPU external VM; 0 = alert-only)
    "external_max_wall_hours": 0.0,  # optional cap (>0 = alert if external VM runs past N wall hours; 0 = off)
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS vast_slots (
  slot INTEGER PRIMARY KEY,
  state TEXT NOT NULL DEFAULT 'empty',
  label TEXT,
  offer_id INTEGER,
  instance_id INTEGER,
  gpu_name TEXT DEFAULT '',
  num_gpus INTEGER DEFAULT 0,
  vram_gb REAL DEFAULT 0,
  dph REAL DEFAULT 0,
  image TEXT DEFAULT '',
  disk_gb INTEGER DEFAULT 0,
  ssh_host TEXT DEFAULT '',
  ssh_port INTEGER DEFAULT 0,
  project TEXT DEFAULT '',
  queue_item_id INTEGER,
  task_title TEXT DEFAULT '',
  task_pid INTEGER,
  task_log TEXT DEFAULT '',
  created_at TEXT,
  idle_since TEXT,
  ttl_until TEXT,
  last_error TEXT DEFAULT '',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vast_budget_reservations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  queue_item_id INTEGER,
  item_key TEXT DEFAULT '',
  slot INTEGER,
  label TEXT DEFAULT '',
  instance_id INTEGER,
  status TEXT NOT NULL DEFAULT 'reserved_open',
  hard_budget_usd REAL NOT NULL,
  dph_total REAL NOT NULL DEFAULT 0,
  storage_cost REAL NOT NULL DEFAULT 0,
  inet_down_cost REAL NOT NULL DEFAULT 0,
  inet_up_cost REAL NOT NULL DEFAULT 0,
  disk_gb INTEGER NOT NULL DEFAULT 0,
  expected_download_gib REAL NOT NULL DEFAULT 0,
  expected_upload_gb REAL NOT NULL DEFAULT 0,
  reserved_usd REAL NOT NULL DEFAULT 0,
  settled_usd REAL,
  started_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  settled_at TEXT
);
CREATE INDEX IF NOT EXISTS vast_res_status ON vast_budget_reservations(status, project, item_key);
CREATE INDEX IF NOT EXISTS vast_res_inst ON vast_budget_reservations(instance_id, status);
"""


def _state_root():
    return os.path.expanduser(os.environ.get("SB_STATE", STATE))


def logs_dir():
    d = os.path.join(_state_root(), "vast_logs")
    private_dir(d)
    return d


def audit_path():
    return os.path.join(_state_root(), "vast_chainer.jsonl")


def _audit(action, **fields):
    p = audit_path()
    private_dir(os.path.dirname(p))
    rec = {"ts": now(), "action": action, **fields}
    try:
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.chmod(p, 0o600)
    except OSError:
        pass


def init(store):
    """Ensure vast_slots table exists idempotently."""
    with store.lock:
        store.db.executescript(SCHEMA)


def settings(store):
    cfg = dict(DEFAULTS)
    cfg.update(store.setting("vast_chainer", {}) or {})
    return cfg


def set_settings(store, upd):
    cfg = {**settings(store), **{k: v for k, v in (upd or {}).items() if k in DEFAULTS}}
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["max_slots"] = max(1, min(int(cfg["max_slots"]), 12))
    cfg["warm_standby"] = bool(cfg["warm_standby"])
    cfg["min_credit_usd"] = max(0.5, float(cfg["min_credit_usd"]))
    cfg["max_dph_per_slot"] = max(0.05, min(float(cfg["max_dph_per_slot"]), 25.0))
    cfg["max_total_dph"] = max(0.10, min(float(cfg["max_total_dph"]), 60.0))
    preset = str(cfg.get("gpu_preset") or "rtxp6k").strip()
    if upd and "gpu_preset" in upd and preset in GPU_PRESETS and "default_gpu_query" not in upd:
        cfg["default_gpu_query"] = GPU_PRESETS[preset]
    cfg["gpu_preset"] = preset if (preset in GPU_PRESETS or preset == "custom") else "custom"
    cfg["default_gpu_query"] = str(cfg.get("default_gpu_query") or GPU_PRESETS["rtxp6k"]).strip()
    cfg["default_image"] = str(cfg.get("default_image") or DEFAULT_IMAGE).strip()
    cfg["default_disk_gb"] = max(16, min(int(cfg["default_disk_gb"]), 1000))
    cfg["hard_ttl_min"] = max(10, min(int(cfg["hard_ttl_min"]), 24 * 60))
    cfg["idle_teardown_s"] = max(0, min(int(cfg["idle_teardown_s"]), 3600))
    cfg["boot_timeout_s"] = max(60, min(int(cfg["boot_timeout_s"]), 1800))
    if isinstance(cfg.get("projects"), str):
        cfg["projects"] = [x.strip() for x in cfg["projects"].split(",") if x.strip()]
    elif isinstance(cfg.get("projects"), list):
        cfg["projects"] = [str(x).strip() for x in cfg["projects"] if str(x).strip()]
    else:
        cfg["projects"] = []
    cfg["notify_agent"] = str(cfg.get("notify_agent") or "").strip()
    cfg["external_orphan_min"] = max(1, min(int(cfg.get("external_orphan_min", 15)), 24 * 60))
    cfg["external_orphan_min_dph"] = max(0.0, float(cfg.get("external_orphan_min_dph", 1.0)))
    cfg["external_max_idle_min"] = max(0, min(int(cfg.get("external_max_idle_min", 0)), 24 * 60))
    cfg["external_max_wall_hours"] = max(0.0, min(float(cfg.get("external_max_wall_hours", 0.0)), 24.0 * 14))
    store.set_setting("vast_chainer", cfg)
    _audit("config_updated", **{k: cfg[k] for k in ("enabled", "max_slots", "warm_standby", "max_dph_per_slot", "min_credit_usd")})
    return cfg


def _vast_bin():
    found = shutil.which("vastai")
    if found:
        return found
    p = os.path.expanduser("~/.local/bin/vastai")
    return p if os.path.exists(p) else "vastai"


class VastDriver:
    """Rate-paced `vastai` CLI wrapper (never fires two calls closer than PACE_S)."""

    def __init__(self, bin_path=None, pace_s=PACE_S):
        self.bin_path = bin_path or _vast_bin()
        self.pace_s = float(pace_s)
        self._lock = threading.Lock()
        self._last_call = 0.0

    def _pace(self):
        with self._lock:
            wait = self.pace_s - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def _run_json(self, args, timeout=45):
        self._pace()
        proc = subprocess.run([self.bin_path, *args, "--raw"], capture_output=True, text=True, timeout=timeout)
        raw = (proc.stdout or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"vastai {' '.join(args[:2])} rc={proc.returncode}: {(proc.stderr or raw)[:240]}")
        if not raw:
            return None
        # Some vastai subcommands print warnings before JSON
        for ch in ("[", "{"):
            if ch in raw:
                idx = min((raw.index(c) for c in ("[", "{") if c in raw), default=0)
                return json.loads(raw[idx:])
        return json.loads(raw)

    def show_user(self):
        return self._run_json(["show", "user"])

    def show_instances(self):
        res = self._run_json(["show", "instances"])
        return res if isinstance(res, list) else []

    def search_offers(self, query, order="dph_total", limit=20):
        res = self._run_json(["search", "offers", query, "-o", order, "--limit", str(int(limit))])
        return res if isinstance(res, list) else []

    def create_instance(self, offer_id, image, disk_gb, label, env=None):
        args = ["create", "instance", str(int(offer_id)), "--image", image, "--disk", str(int(disk_gb)),
                "--label", label, "--ssh", "--direct"]
        if env:
            args += ["--env", " ".join(f"-e {k}={v}" for k, v in sorted(env.items()))]
        doc = self._run_json(args, timeout=60)
        if not isinstance(doc, dict) or not doc.get("success") or "new_contract" not in doc:
            raise RuntimeError(f"create instance failed: {str(doc)[:240]}")
        return int(doc["new_contract"])

    def destroy_instance(self, instance_id):
        self._pace()
        proc = subprocess.run(
            [self.bin_path, "destroy", "instance", str(int(instance_id)), "--yes", "--raw"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45,
        )
        raw = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode != 0:
            if any(k in raw.lower() for k in ("not found", "no such instance", "404")):
                return True
            _audit("destroy_cli_error", instance_id=int(instance_id), rc=proc.returncode, out=raw[:260])
            return False
        if "{" in raw:
            try:
                doc = json.loads(raw[raw.index("{"):])
                if isinstance(doc, dict):
                    if doc.get("success") is True:
                        return True
                    msg = str(doc.get("msg") or doc.get("error") or "").lower()
                    if any(k in msg for k in ("not found", "no such", "destroyed", "deleted")):
                        return True
                    _audit("destroy_api_rejected", instance_id=int(instance_id), doc=str(doc)[:260])
                    return False
            except ValueError:
                pass
        if "destroying instance" in raw.lower():
            return True
        _audit("destroy_unconfirmed", instance_id=int(instance_id), out=raw[:260])
        return False


def _pid_alive(pid):
    """True if local process `pid` exists and is not a zombie."""
    if not pid:
        return False
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8") as f:
            st = f.read().rsplit(")", 1)[-1].split()
        return bool(st) and st[0] != "Z"
    except OSError:
        return False


def _ssh_probe(host, port, timeout=12):
    if not host or not port:
        return False
    try:
        r = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
             "-o", f"ConnectTimeout={int(timeout)}", "-p", str(int(port)), f"root@{host}", "echo SB_VAST_READY"],
            capture_output=True, text=True, timeout=timeout + 5,
        )
        return r.returncode == 0 and "SB_VAST_READY" in (r.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def is_vast_pool(pool):
    p = (pool or "").strip().lower()
    return p == "vast" or p.startswith("vast_") or p.startswith("vast-")


def _pool_preset(pool):
    p = (pool or "").strip().lower()
    for sep in ("vast_", "vast-"):
        if p.startswith(sep):
            cand = p[len(sep):]
            if cand in GPU_PRESETS:
                return cand
    return ""


def _task_spec(item, cfg):
    """Extract Vast offer/compatibility spec from a canonical sb queue item."""
    p = item.get("payload") or {}
    r = item.get("resources") or {}
    preset = str(p.get("gpu_preset") or _pool_preset(item.get("pool")) or "").strip()
    gpu_name = str(p.get("gpu_name") or "").strip()
    num_gpus = int(p.get("num_gpus") or (2 if preset == "rtxp6k-2x" else 4 if preset == "rtxp6k-4x" else 1))
    min_vram_gb = float(p.get("min_vram_gb") or r.get("gpu_gib") or (90 if preset.startswith("rtxp6k") else 0))
    image = str(p.get("image") or cfg["default_image"]).strip()
    disk_gb = int(p.get("disk_gb") or cfg["default_disk_gb"])
    max_dph = float(p.get("max_dph") or cfg["max_dph_per_slot"])
    custom_q = str(p.get("gpu_query") or "").strip()
    if custom_q:
        query = custom_q
    elif preset and preset in GPU_PRESETS:
        query = f"{GPU_PRESETS[preset]} dph_total<={max_dph:.2f}"
    else:
        base = cfg["default_gpu_query"]
        if gpu_name:
            base = re.sub(r"\bgpu_name\s+in\s+\[[^\]]+\]|\bgpu_name=\S+", "", base).strip()
            base = f"gpu_name={gpu_name.replace(' ', '_')} {base}".strip()
        if num_gpus != 1:
            base = re.sub(r"\bnum_gpus=\d+\b", "", base).strip()
            base = f"{base} num_gpus={num_gpus}".strip()
        if min_vram_gb > 0:
            base = re.sub(r"\bgpu_ram>=\d+(?:\.\d+)?\b", "", base).strip()
            base = f"{base} gpu_ram>={int(min_vram_gb)}".strip()
        query = f"{base} dph_total<={max_dph:.2f}".strip()
    raw_hard_ttl = p.get("hard_ttl_s")
    hard_ttl_s = None
    if raw_hard_ttl not in (None, "") and not isinstance(raw_hard_ttl, bool):
        val = int(float(raw_hard_ttl))
        if val > 0:
            hard_ttl_s = max(60, min(val, int(cfg["hard_ttl_min"]) * 60))
    return {
        "preset": preset or cfg.get("gpu_preset") or "rtxp6k",
        "gpu_name": gpu_name,
        "num_gpus": num_gpus,
        "min_vram_gb": min_vram_gb,
        "image": image,
        "disk_gb": disk_gb,
        "max_dph": max_dph,
        "query": query,
        "exec_mode": "local_driver" if p.get("local_driver") or p.get("exec_mode") == "local_driver" else "remote_ssh",
        "pull_paths": p.get("pull_paths") or [],
        "single_rental_canary": bool(p.get("single_rental_canary")),
        "hard_ttl_s": hard_ttl_s,
        "hard_budget_usd": float(p["hard_budget_usd"]) if p.get("hard_budget_usd") not in (None, "") else None,
        "expected_download_gib": max(0.0, float(p.get("expected_download_gib") or 0.0)),
        "expected_upload_gb": max(0.0, float(p.get("expected_upload_gb") or 0.0)),
        "max_inet_down_cost": float(p["max_inet_down_cost"]) if p.get("max_inet_down_cost") not in (None, "") else None,
        "warm_handoff": bool(p.get("warm_handoff")),
        "release_on_exit": bool(p.get("release_on_exit")),
    }


GIB_TO_GB = 1.073741824  # exact SI gigabytes per binary GiB for Vast billing
TEARDOWN_BUFFER_S = 180.0
BOOT_BUFFER_S = 120.0


def _offer_rate_and_transfer(offer, disk_gb, expected_download_gib=0.0, expected_upload_gb=0.0):
    """Return (hourly_total_usd, transfer_usd, storage_cost, inet_down_cost, inet_up_cost) for a Vast offer."""
    dph = max(0.0, float(offer.get("dph_total") or 0.0))
    storage_cost = max(0.0, float(offer.get("storage_cost") or 0.0))
    inet_down_cost = max(0.0, float(offer.get("inet_down_cost") or 0.0))
    inet_up_cost = max(0.0, float(offer.get("inet_up_cost") or 0.0))
    storage_dph = (storage_cost / (30.0 * 24.0)) * float(disk_gb or 0)
    # Vast dph_total normally includes GPU + base; add storage_dph conservatively if storage_cost is present
    hourly = dph + storage_dph
    transfer = max(0.0, float(expected_download_gib)) * GIB_TO_GB * inet_down_cost + max(0.0, float(expected_upload_gb)) * inet_up_cost
    return hourly, transfer, storage_cost, inet_down_cost, inet_up_cost


def _reservation_key(item):
    return (item.get("key") or f"item:{item['id']}").strip()


def _prior_budget_exposure(store, project, item_key):
    """Sum of settled + currently open reserved USD for (project, item_key)."""
    rows = store.q(
        "SELECT status, reserved_usd, settled_usd FROM vast_budget_reservations WHERE project=? AND item_key=?",
        (project, item_key),
    )
    total = 0.0
    for r in rows:
        if r["status"] == "settled" and r["settled_usd"] is not None:
            total += float(r["settled_usd"])
        elif r["status"] in ("reserved_open", "reserved_teardown_pending"):
            total += float(r["reserved_usd"] or 0.0)
    return round(total, 5)


def _accrued_reservation_usd(res_row, now_ep=None, include_teardown=True):
    """Compute accrued + transfer (+ optional teardown buffer) USD for a reservation row."""
    now_ep = now_ep or time.time()
    elapsed_s = max(0.0, now_ep - epoch(res_row.get("started_at")))
    if include_teardown:
        elapsed_s += TEARDOWN_BUFFER_S
    storage_dph = (float(res_row.get("storage_cost") or 0.0) / (30.0 * 24.0)) * float(res_row.get("disk_gb") or 0)
    hourly = float(res_row.get("dph_total") or 0.0) + storage_dph
    transfer = (
        float(res_row.get("expected_download_gib") or 0.0) * GIB_TO_GB * float(res_row.get("inet_down_cost") or 0.0)
        + float(res_row.get("expected_upload_gb") or 0.0) * float(res_row.get("inet_up_cost") or 0.0)
    )
    return round((elapsed_s / 3600.0) * hourly + transfer, 5)


def is_compatible(slot_row, item, cfg):
    """True if an already-running warm Vast slot can immediately run `item` without reprovisioning."""
    spec = _task_spec(item, cfg)
    if spec["num_gpus"] and int(slot_row.get("num_gpus") or 0) != spec["num_gpus"]:
        return False
    if spec["gpu_name"]:
        have = (slot_row.get("gpu_name") or "").lower().replace("_", " ")
        want = spec["gpu_name"].lower().replace("_", " ")
        if want not in have:
            return False
    if spec["min_vram_gb"] > 0 and float(slot_row.get("vram_gb") or 0) + 0.5 < spec["min_vram_gb"]:
        return False
    if spec["image"] and slot_row.get("image") and spec["image"] != slot_row["image"]:
        return False
    if float(slot_row.get("dph") or 0) > spec["max_dph"] + 0.01:
        return False
    return True


def _runnable_vast_items(store, cfg):
    """All runnable `pool='vast'` / `vast_*` / `vast-*` queue items across permitted projects, ordered by priority ASC, id ASC."""
    queues.init(store)
    sql = "SELECT * FROM project_queue WHERE (pool='vast' OR pool LIKE 'vast_%' OR pool LIKE 'vast-%') AND state='queued'"
    args = []
    if cfg.get("projects"):
        qs = ",".join("?" for _ in cfg["projects"])
        sql += f" AND project IN ({qs})"
        args.extend(cfg["projects"])
    sql += " ORDER BY priority ASC, id ASC"
    rows = store.q(sql, tuple(args))
    out = []
    for r in rows:
        blocked, _ = queues._dep_status(store, r["depends_on"])
        if not blocked:
            out.append(queues._item_view(store, r))
    return out


class VastManager:
    """Hub-resident Vast.ai 6-slot chaining controller."""

    def __init__(self, hub, driver=None, ssh_probe_fn=None, runner_fn=None):
        self.hub = hub
        self.driver = driver or VastDriver()
        self.ssh_probe = ssh_probe_fn or _ssh_probe
        self.runner_fn = runner_fn  # optional test injection for task execution
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._loop_started = False
        self._procs = {}  # slot -> (Popen, log_fp, item_dict, thread)
        self._last_user_check = 0.0
        self._last_poll_at = None
        self._credit_usd = None
        self._external_instances = []
        self._ext_first_seen = {}    # instance_id -> first epoch observed live
        self._ext_orphan_since = {}  # instance_id -> first epoch seen with 0 matching local sb jobs
        self._ext_idle_since = {}    # instance_id -> first epoch seen orphaned AND <5% GPU util
        self._ext_orphans = []       # currently flagged external orphan records
        self._force_poll = False
        self._last_error = None
        self._last_instances = []
        init(hub.s)

    def wake(self):
        """Wake the dedicated Vast chainer loop immediately (e.g. on vast queue enqueue, toggle, or job stop)."""
        self._force_poll = True
        self._wake.set()

    def start_loop(self, every=12.0):
        """Start the dedicated Vast chainer background thread (decoupled from fleet_tick)."""
        if self._loop_started:
            return
        self._loop_started = True

        def _run():
            while not self.hub.stop_flag.is_set():
                self._wake.clear()
                try:
                    self.tick()
                except Exception as e:
                    self._last_error = str(e)
                self._wake.wait(every)

        threading.Thread(target=_run, daemon=True, name="vast-chainer").start()

    def _slot_row(self, slot):
        return self.hub.s.one("SELECT * FROM vast_slots WHERE slot=?", (int(slot),))

    def _all_slots(self):
        return self.hub.s.q("SELECT * FROM vast_slots ORDER BY slot ASC")

    def _save_slot(self, slot, **fields):
        fields["updated_at"] = now()
        cur = self._slot_row(slot)
        if cur:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.hub.s.x(f"UPDATE vast_slots SET {cols} WHERE slot=?", (*fields.values(), int(slot)))
        else:
            fields["slot"] = int(slot)
            cols = ", ".join(fields.keys())
            qs = ", ".join("?" for _ in fields)
            self.hub.s.x(f"INSERT INTO vast_slots({cols}) VALUES({qs})", tuple(fields.values()))
        return self._slot_row(slot)

    def _clear_slot(self, slot, err=""):
        self._save_slot(
            slot, state="empty", label=None, offer_id=None, instance_id=None,
            gpu_name="", num_gpus=0, vram_gb=0, dph=0, image="", disk_gb=0,
            ssh_host="", ssh_port=0, project="", queue_item_id=None, task_title="",
            task_pid=None, task_log="", created_at=None, idle_since=None, ttl_until=None,
            last_error=err[:400],
        )

    def _free_slot_num(self, max_slots):
        used = {r["slot"] for r in self._all_slots() if r["state"] != "empty"}
        for n in range(1, max_slots + 1):
            if n not in used:
                return n
        return None

    def _notify(self, text, idem=None):
        cfg = settings(self.hub.s)
        target = cfg.get("notify_agent")
        if target and self.hub.s.agent(target):
            try:
                self.hub.s.enqueue(target, f"VAST CHAINER: {text}", frm="system", idem=idem)
            except Exception:
                pass

    def _stop_slot_proc(self, slot):
        rec = self._procs.pop(slot, None)
        if not rec:
            return
        proc = rec.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _write_handoff_file(self, slot, item_id, doc):
        p = os.path.join(logs_dir(), f"handoff-slot-{slot}-item-{item_id}.json")
        tmp = p + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        except OSError:
            pass
        return p

    def _settle_reservations_for(self, *, instance_id=None, label=None, slot=None, status="settled", zero_bill=False):
        """Deterministically settle or release open budget reservations for a slot/instance/label."""
        conds, args = ["status IN ('reserved_open','reserved_teardown_pending')"], []
        if instance_id:
            conds.append("instance_id=?")
            args.append(int(instance_id))
        elif label:
            conds.append("label=?")
            args.append(label)
        elif slot is not None:
            conds.append("slot=?")
            args.append(int(slot))
        else:
            return []
        rows = self.hub.s.q(f"SELECT * FROM vast_budget_reservations WHERE {' AND '.join(conds)}", tuple(args))
        settled = []
        ts = now()
        for r in rows:
            amt = 0.0 if zero_bill else _accrued_reservation_usd(r, include_teardown=False)
            self.hub.s.x(
                "UPDATE vast_budget_reservations SET status=?, settled_usd=?, updated_at=?, settled_at=? WHERE id=?",
                (status, amt, ts, ts, r["id"]),
            )
            _audit("budget_settled", reservation_id=r["id"], instance_id=r.get("instance_id"),
                   item_key=r.get("item_key"), status=status, settled_usd=amt)
            settled.append((r["id"], amt))
        return settled

    def _destroy_slot(self, slot_row, reason):
        slot = slot_row["slot"]
        iid = slot_row.get("instance_id")
        lbl = slot_row.get("label") or ""
        prev_item = slot_row.get("queue_item_id")
        self._stop_slot_proc(slot)
        # Mark any open reservation on this slot/instance as teardown-pending before destroy
        if iid:
            self.hub.s.x(
                "UPDATE vast_budget_reservations SET status='reserved_teardown_pending', updated_at=? "
                "WHERE instance_id=? AND status='reserved_open'",
                (now(), int(iid)),
            )
        # If a queue item was still active on this slot, fail or release cleanly
        if slot_row.get("queue_item_id") and slot_row.get("project"):
            try:
                it = queues.show(self.hub.s, slot_row["project"], slot_row["queue_item_id"])
                if it["state"] in ("claimed", "running"):
                    is_canary = bool((it.get("payload") or {}).get("single_rental_canary")) or int(it.get("max_attempts") or 1) <= 1
                    act = "release" if (not is_canary and ("halt" in reason.lower() or "off" in reason.lower())) else "fail"
                    queues.transition(self.hub.s, slot_row["project"], it["id"], act,
                                      {"error": reason, "note": reason, "requeue": False}, actor=f"vast-slot-{slot}")
            except Exception:
                pass
        if iid:
            ok = False
            for _ in range(3):
                try:
                    if self.driver.destroy_instance(iid):
                        # Verify disappearance from live provider list before clearing vast_slots
                        still = [
                            int(x["id"]) for x in self.driver.show_instances()
                            if int(x.get("id") or -1) == int(iid)
                            and str(x.get("actual_status") or "").lower() not in ("destroyed", "deleted")
                        ]
                        if not still:
                            ok = True
                            break
                except Exception as e:
                    self._last_error = str(e)
            _audit("destroy", slot=slot, instance_id=iid, ok=ok, reason=reason)
            if not ok:
                self._save_slot(slot, state="destroy_retry", last_error=f"destroy unconfirmed ({reason})")
                return False
            settled = self._settle_reservations_for(instance_id=iid, status="settled")
            if prev_item:
                self._write_handoff_file(slot, prev_item, {
                    "acknowledged": True, "disposition": "destroyed", "destroyed_confirmed": True,
                    "slot": slot, "instance_id": iid, "label": lbl, "reason": reason,
                    "settled_usd": settled[0][1] if settled else None, "updated_at": now(),
                })
        elif lbl:
            self._settle_reservations_for(label=lbl, status="released", zero_bill=True)
        self._clear_slot(slot)
        return True

    def _launch_task_on_slot(self, slot_row, item, cfg):
        slot = slot_row["slot"]
        iid = slot_row["instance_id"]
        spec = _task_spec(item, cfg)
        eff_ttl_s = int(spec["hard_ttl_s"]) if spec.get("hard_ttl_s") else int(cfg["hard_ttl_min"] * 60)
        log_path = os.path.join(logs_dir(), f"slot-{slot}-item-{item['id']}-{int(time.time())}.log")
        queues.transition(
            self.hub.s, item["project"], item["id"], "start",
            {"claimed_by": f"vast-s{slot}:{iid}", "lease_s": eff_ttl_s,
             "note": f"running on Vast slot {slot} (instance {iid}, {slot_row['gpu_name']} ${slot_row['dph']:.2f}/h)"},
            actor=f"vast-slot-{slot}",
        )
        # Enforce tighter per-item hard_ttl_s on warm-chained slots without ever extending an existing TTL
        ttl_upd = {}
        if spec.get("hard_ttl_s"):
            want_ttl_ep = time.time() + eff_ttl_s
            cur_ttl_ep = epoch(slot_row.get("ttl_until"))
            if not cur_ttl_ep or want_ttl_ep < cur_ttl_ep:
                ttl_upd["ttl_until"] = iso_from_epoch(want_ttl_ep)
        self._save_slot(
            slot, state="running", project=item["project"], queue_item_id=item["id"],
            task_title=item["title"][:120], task_log=log_path, idle_since=None, last_error="", **ttl_upd,
        )
        _audit("task_start", slot=slot, instance_id=iid, project=item["project"], item_id=item["id"],
               mode=spec["exec_mode"], log=log_path)

        res_row = self.hub.s.one(
            "SELECT * FROM vast_budget_reservations WHERE instance_id=? AND status='reserved_open' ORDER BY id DESC LIMIT 1",
            (int(iid),),
        ) if iid else None
        handoff_mode = "warm_handoff" if spec["warm_handoff"] else "manager_release"
        eff_ttl_until = ttl_upd.get("ttl_until") or slot_row.get("ttl_until") or ""
        handoff_file = self._write_handoff_file(slot, item["id"], {
            "acknowledged": True,
            "mode": handoff_mode,
            "warm_handoff": bool(spec["warm_handoff"]),
            "release_on_exit": bool(spec["release_on_exit"]),
            "single_rental_canary": bool(spec["single_rental_canary"]),
            "slot": slot,
            "instance_id": iid,
            "label": slot_row.get("label") or "",
            "project": item["project"],
            "queue_item_id": item["id"],
            "hard_budget_usd": spec["hard_budget_usd"],
            "reservation_id": res_row["id"] if res_row else None,
            "reserved_usd": res_row["reserved_usd"] if res_row else None,
            "ttl_until": eff_ttl_until,
            "created_at": now(),
        })

        if self.runner_fn is not None:
            self._procs[slot] = {"proc": None, "starting": True, "item": item, "log": log_path}
            try:
                rc, summary = self.runner_fn(slot_row, item, spec)
            finally:
                self._procs.pop(slot, None)
            self._finish_task(slot, item, rc, summary, log_path)
            return

        env = dict(os.environ)
        env.update({
            "SB_QUEUE_ITEM_ID": str(item["id"]),
            "SB_QUEUE_PROJECT": item["project"],
            "SB_VAST_SLOT": str(slot),
            "SB_VAST_INSTANCE_ID": str(iid),
            "SB_VAST_MANAGER_OWNED": "1",
            "SB_VAST_HANDOFF_MODE": handoff_mode,
            "SB_VAST_HANDOFF_ACK": "1" if spec["warm_handoff"] else "0",
            "SB_VAST_HANDOFF_FILE": handoff_file,
            "SB_VAST_TTL_UNTIL": str(eff_ttl_until),
            "VAST_INSTANCE_ID": str(iid),
            "VAST_SSH_HOST": slot_row["ssh_host"],
            "VAST_SSH_PORT": str(slot_row["ssh_port"]),
            "VAST_GPU_NAME": slot_row["gpu_name"],
            "VAST_DPH": f"{slot_row['dph']:.4f}",
        })
        if spec["hard_budget_usd"] is not None:
            env["SB_VAST_HARD_BUDGET_USD"] = f"{spec['hard_budget_usd']:.4f}"
        if res_row:
            env["SB_VAST_RESERVATION_ID"] = str(res_row["id"])
            env["SB_VAST_STORAGE_COST"] = f"{float(res_row['storage_cost'] or 0.0):.6f}"
            env["SB_VAST_INET_DOWN_COST"] = f"{float(res_row['inet_down_cost'] or 0.0):.6f}"
            env["SB_VAST_INET_UP_COST"] = f"{float(res_row['inet_up_cost'] or 0.0):.6f}"
        cmd_text = item.get("command") or ""
        if not cmd_text:
            self._finish_task(slot, item, 2, "queue item has empty command", log_path)
            return

        if spec["exec_mode"] == "local_driver":
            argv = ["bash", "-lc", cmd_text]
            cwd = item.get("cwd") or os.path.expanduser("~")
        else:
            remote_env = f"export SB_QUEUE_ITEM_ID={shlex.quote(str(item['id']))} SB_VAST_INSTANCE_ID={shlex.quote(str(iid))}; "
            argv = [
                "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4", "-o", "ConnectTimeout=20",
                "-p", str(int(slot_row["ssh_port"])), f"root@{slot_row['ssh_host']}",
                remote_env + cmd_text,
            ]
            cwd = None

        def worker():
            rc, err_msg = -1, ""
            try:
                with open(log_path, "w", encoding="utf-8") as lf:
                    proc = subprocess.Popen(
                        argv, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                        cwd=cwd, env=env, start_new_session=True,
                    )
                    self._procs[slot] = {"proc": proc, "item": item, "log": log_path}
                    self._save_slot(slot, task_pid=proc.pid)
                    rc = proc.wait()
                # Optional artifact pull back to local host on success
                if rc == 0 and spec["exec_mode"] == "remote_ssh" and spec["pull_paths"]:
                    for pair in spec["pull_paths"]:
                        if isinstance(pair, dict) and pair.get("src") and pair.get("dst"):
                            os.makedirs(os.path.dirname(pair["dst"]) or ".", exist_ok=True)
                            subprocess.run(
                                ["scp", "-r", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                                 "-o", "UserKnownHostsFile=/dev/null", "-P", str(int(slot_row["ssh_port"])),
                                 f"root@{slot_row['ssh_host']}:{pair['src']}", pair["dst"]],
                                capture_output=True, timeout=300,
                            )
            except Exception as e:
                err_msg = str(e)
            finally:
                self._procs.pop(slot, None)
            self._finish_task(slot, item, rc, err_msg, log_path)

        # Register in-process worker marker BEFORE starting thread so concurrent tick() never mistakes a fresh launch for a restart orphan
        self._procs[slot] = {"proc": None, "starting": True, "item": item, "log": log_path}
        threading.Thread(target=worker, daemon=True, name=f"vast-slot-{slot}").start()

    def _finish_task(self, slot, item, rc, err_msg, log_path):
        tail = ""
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                lines = [l.strip() for l in f.read().splitlines() if l.strip()]
                tail = " | ".join(lines[-2:])[-240:]
        except OSError:
            pass
        if rc == 0:
            try:
                queues.transition(
                    self.hub.s, item["project"], item["id"], "done",
                    {"result_path": log_path, "summary": tail or f"vast slot {slot} exit 0"},
                    actor=f"vast-slot-{slot}",
                )
            except Exception:
                pass
            _audit("task_done", slot=slot, project=item["project"], item_id=item["id"], log=log_path)
        else:
            err = err_msg or tail or f"vast slot {slot} exited {rc}"
            try:
                queues.transition(
                    self.hub.s, item["project"], item["id"], "fail",
                    {"error": err[:500]}, actor=f"vast-slot-{slot}",
                )
            except Exception:
                pass
            _audit("task_failed", slot=slot, project=item["project"], item_id=item["id"], rc=rc, error=err[:300])
        cur = self._slot_row(slot)
        if cur and cur["state"] == "running" and cur["queue_item_id"] == item["id"]:
            p = item.get("payload") or {}
            if p.get("release_on_exit") or (p.get("single_rental_canary") and not p.get("warm_handoff")):
                # Explicit release-on-exit / single-rental canary: immediately move to destroy_retry so zero warm hold
                self._save_slot(slot, state="destroy_retry", project="", queue_item_id=None,
                                task_title="", task_pid=None, idle_since=now(),
                                last_error="release_on_exit after task completion")
            else:
                self._save_slot(slot, state="idle_warm", project="", queue_item_id=None,
                                task_title="", task_pid=None, idle_since=now())
            # Trigger immediate chaining or zero-idle kill (skip when synchronous test runner_fn used)
            if self.runner_fn is None:
                self.wake()

    def _rent_for_item(self, slot, item, cfg, current_spend, offer_cache=None, used_offers=None):
        spec = _task_spec(item, cfg)
        is_canary = bool(spec.get("single_rental_canary"))
        hard_budget = spec.get("hard_budget_usd")
        item_key = _reservation_key(item)
        prior_usd = _prior_budget_exposure(self.hub.s, item["project"], item_key) if hard_budget is not None else 0.0
        if hard_budget is not None and prior_usd >= hard_budget - 0.01:
            msg = f"hard_budget_usd exhausted (${prior_usd:.2f}/${hard_budget:.2f} committed/reserved)"
            queues.transition(self.hub.s, item["project"], item["id"], "fail",
                              {"error": msg, "requeue": False}, actor=f"vast-slot-{slot}")
            return False, msg

        if current_spend + 0.01 >= cfg["max_total_dph"]:
            return False, f"total $/h cap reached (${current_spend:.2f}/${cfg['max_total_dph']:.2f})"
        avail_dph = min(spec["max_dph"], cfg["max_total_dph"] - current_spend)
        offer_cache = offer_cache if offer_cache is not None else {}
        used_offers = used_offers if used_offers is not None else set()
        if spec["query"] in offer_cache:
            offers = offer_cache[spec["query"]]
        else:
            try:
                offers = self.driver.search_offers(spec["query"], order="dph_total", limit=30)
                offer_cache[spec["query"]] = offers
            except Exception as e:
                return False, f"search offers failed: {e}"

        def _offer_ok(o):
            if int(o.get("id") or 0) in used_offers:
                return False
            if float(o.get("dph_total") or 999) > avail_dph:
                return False
            if spec["num_gpus"] and int(o.get("num_gpus") or 0) != spec["num_gpus"]:
                return False
            raw_r = float(o.get("gpu_ram") or 0)
            vram_gb_o = raw_r / 1024.0 if raw_r > 256 else raw_r
            if spec["min_vram_gb"] > 0 and vram_gb_o + 0.5 < spec["min_vram_gb"]:
                return False
            hourly, transfer, _, inet_dn, _ = _offer_rate_and_transfer(
                o, spec["disk_gb"], spec["expected_download_gib"], spec["expected_upload_gb"],
            )
            if spec["max_inet_down_cost"] is not None and inet_dn > spec["max_inet_down_cost"]:
                return False
            if hard_budget is not None:
                min_burn = ((BOOT_BUFFER_S + TEARDOWN_BUFFER_S) / 3600.0) * hourly + transfer
                if prior_usd + min_burn >= hard_budget:
                    return False
            return True

        good = sorted([o for o in offers if _offer_ok(o)], key=lambda o: float(o.get("dph_total") or 999))
        if not good:
            return False, f"no distinct Vast offer <= ${avail_dph:.2f}/h fitting budget/constraints for {spec['query']!r}"

        eff_ttl_s = float(spec["hard_ttl_s"]) if spec.get("hard_ttl_s") else float(cfg["hard_ttl_min"]) * 60.0

        # Claim the queue item BEFORE renting so two slots never double-rent for the same item
        claimed = queues.claim(
            self.hub.s, item["project"], actor=f"vast-slot-{slot}", pool=item["pool"],
            item_id=item["id"], lease_s=int(eff_ttl_s),
        )
        if not claimed:
            return False, "item already claimed"

        candidates = good[:1] if is_canary else good[:3]
        last_err = ""
        for offer in candidates:
            offer_id = int(offer["id"])
            used_offers.add(offer_id)
            dph = float(offer.get("dph_total") or 0)
            gpu_name = str(offer.get("gpu_name") or "")
            num_gpus = int(offer.get("num_gpus") or 1)
            raw_ram = float(offer.get("gpu_ram") or 0)
            vram_gb = round(raw_ram / 1024.0, 1) if raw_ram > 256 else round(raw_ram, 1)
            hourly, transfer, st_cost, dn_cost, up_cost = _offer_rate_and_transfer(
                offer, spec["disk_gb"], spec["expected_download_gib"], spec["expected_upload_gb"],
            )
            ttl_s = eff_ttl_s
            reserved_usd = None
            if hard_budget is not None:
                rem = max(0.0, hard_budget - prior_usd)
                if hourly > 0:
                    max_budget_s = max(60.0, ((max(0.0, rem - transfer) / hourly) * 3600.0) - TEARDOWN_BUFFER_S)
                    ttl_s = min(ttl_s, max_budget_s)
                reserved_usd = round(min(rem, ((ttl_s + TEARDOWN_BUFFER_S) / 3600.0) * hourly + transfer), 5)

            label = f"{LABEL_PREFIX}s{slot}-{uuid.uuid4().hex[:8]}"
            ttl_until = iso_from_epoch(time.time() + ttl_s)
            ts = now()

            # Persist PRE_CREATE_INTENT + durable budget reservation BEFORE hitting Vast create API
            res_id = None
            if hard_budget is not None:
                with self.hub.s.lock:
                    cur_r = self.hub.s.db.execute(
                        """INSERT INTO vast_budget_reservations(
                           project,queue_item_id,item_key,slot,label,instance_id,status,hard_budget_usd,
                           dph_total,storage_cost,inet_down_cost,inet_up_cost,disk_gb,expected_download_gib,
                           expected_upload_gb,reserved_usd,started_at,updated_at)
                           VALUES(?,?,?,?,?,NULL,'reserved_open',?,?,?,?,?,?,?,?,?,?,?)""",
                        (item["project"], item["id"], item_key, slot, label, hard_budget, dph, st_cost, dn_cost,
                         up_cost, spec["disk_gb"], spec["expected_download_gib"], spec["expected_upload_gb"],
                         reserved_usd, ts, ts),
                    )
                    res_id = cur_r.lastrowid
                    self.hub.s.db.commit()
            self._save_slot(
                slot, state="creating", label=label, offer_id=offer_id, instance_id=None,
                gpu_name=gpu_name, num_gpus=num_gpus, vram_gb=vram_gb, dph=dph,
                image=spec["image"], disk_gb=spec["disk_gb"], project=item["project"],
                queue_item_id=item["id"], task_title=item["title"][:120],
                created_at=ts, ttl_until=ttl_until, last_error="",
            )
            _audit("pre_create", slot=slot, label=label, offer_id=offer_id, dph=dph, gpu=gpu_name,
                   item_id=item["id"], canary=is_canary, reservation_id=res_id, reserved_usd=reserved_usd)
            try:
                iid = self.driver.create_instance(offer_id, spec["image"], spec["disk_gb"], label)
            except Exception as e:
                last_err = str(e)
                _audit("create_failed", slot=slot, label=label, offer_id=offer_id, error=last_err[:300], canary=is_canary)
                # Reconcile by unique label before retrying another offer so timed-out creates never leak an orphan
                reconciled_zero = False
                try:
                    live_after = self.driver.show_instances()
                    matched = [
                        int(x["id"]) for x in live_after
                        if str(x.get("label") or "") == label
                        and str(x.get("actual_status") or "").lower() not in ("destroyed", "deleted")
                    ]
                    if len(matched) == 1:
                        iid = matched[0]
                        if res_id is not None:
                            self.hub.s.x("UPDATE vast_budget_reservations SET instance_id=?, updated_at=? WHERE id=?",
                                         (iid, now(), res_id))
                        self._save_slot(slot, state="booting", instance_id=iid, last_error="")
                        _audit("create_reconciled", slot=slot, label=label, instance_id=iid, offer_id=offer_id)
                        return True, f"reconciled {iid} ({num_gpus}x {gpu_name} ${dph:.2f}/h)"
                    if len(matched) > 1:
                        for dup_id in matched:
                            try:
                                self.driver.destroy_instance(dup_id)
                            except Exception:
                                pass
                        _audit("create_ambiguous_destroyed", slot=slot, label=label, ids=matched)
                        if is_canary:
                            self._save_slot(slot, state="creating",
                                            last_error=f"canary create ambiguous ({matched}); pending reconciliation")
                            return False, f"canary create ambiguous ({matched}); holding slot for reconciliation"
                    else:
                        reconciled_zero = True
                except Exception as rec_err:
                    _audit("create_reconcile_failed", slot=slot, label=label, error=str(rec_err)[:240], canary=is_canary)
                    if is_canary:
                        # Fail-closed: keep slot in state='creating' pending label reconciliation; NEVER issue a 2nd create
                        self._save_slot(slot, state="creating",
                                        last_error=f"canary reconcile failed ({rec_err}); pending reconciliation")
                        return False, f"canary create reconcile failed: {rec_err}"
                if reconciled_zero:
                    self._settle_reservations_for(label=label, status="released", zero_bill=True)
                    if is_canary:
                        queues.transition(self.hub.s, item["project"], item["id"], "fail",
                                          {"error": f"single_rental_canary create failed: {last_err}", "requeue": False},
                                          actor=f"vast-slot-{slot}")
                        self._clear_slot(slot, err=last_err)
                        return False, last_err
                elif is_canary:
                    return False, last_err
                continue
            if res_id is not None:
                self.hub.s.x("UPDATE vast_budget_reservations SET instance_id=?, updated_at=? WHERE id=?",
                             (iid, now(), res_id))
            self._save_slot(slot, state="booting", instance_id=iid)
            _audit("created", slot=slot, label=label, instance_id=iid, dph=dph, gpu=gpu_name,
                   item_id=item["id"], reservation_id=res_id)
            return True, f"rented {iid} ({num_gpus}x {gpu_name} ${dph:.2f}/h)"

        if is_canary:
            queues.transition(self.hub.s, item["project"], item["id"], "fail",
                              {"error": f"single_rental_canary create failed: {last_err}", "requeue": False},
                              actor=f"vast-slot-{slot}")
        else:
            queues.transition(self.hub.s, item["project"], item["id"], "release",
                              {"note": f"vast create failed across {len(candidates)} offers: {last_err}"},
                              actor=f"vast-slot-{slot}")
        self._clear_slot(slot, err=last_err)
        return False, last_err or "all candidate Vast offers failed"

    def tick(self):
        """One deterministic reconciliation + chaining pass (safe to call from hub background loop)."""
        with self._lock:
            init(self.hub.s)
            cfg = settings(self.hub.s)
            halted = bool(hosts.halt_state(self.hub))
            now_ep = time.time()

            # Read live Vast instances when enabled, owned slots exist, external VMs are live (60s), wake() forced, or stale (>180s)
            owned = [r for r in self._all_slots() if r["state"] != "empty"]
            poll_every = 60 if self._external_instances else 180
            need_poll = (
                cfg["enabled"] or bool(owned) or self._force_poll
                or (self._last_poll_at is None) or (now_ep - self._last_poll_at > poll_every)
            )
            self._force_poll = False
            if not need_poll:
                return self.status()

            try:
                live = self.driver.show_instances()
                self._last_instances = live
                self._last_poll_at = now_ep
                self._last_error = None
            except Exception as e:
                self._last_error = str(e)
                return self.status()

            if now_ep - self._last_user_check > 300 or self._credit_usd is None:
                try:
                    u = self.driver.show_user()
                    if isinstance(u, dict) and isinstance(u.get("credit"), (int, float)):
                        self._credit_usd = float(u["credit"])
                    self._last_user_check = now_ep
                except Exception as e:
                    self._last_error = str(e)

            live_by_id = {int(x["id"]): x for x in live if x.get("id") is not None
                          and str(x.get("actual_status") or "").lower() not in ("destroyed", "deleted")}
            live_by_label = {str(x.get("label") or ""): x for x in live_by_id.values() if x.get("label")}

            # Track owned vs external instances cleanly
            owned_ids = set()
            for r in self._all_slots():
                if r["state"] == "empty":
                    continue
                iid = r.get("instance_id")
                inst = live_by_id.get(iid) if iid else live_by_label.get(r.get("label") or "")
                if inst and not iid:
                    iid = int(inst["id"])
                    if r.get("label"):
                        self.hub.s.x("UPDATE vast_budget_reservations SET instance_id=?, updated_at=? WHERE label=? AND instance_id IS NULL",
                                     (iid, now(), r["label"]))
                    next_st = "booting" if r["state"] == "creating" else r["state"]
                    self._save_slot(r["slot"], state=next_st, instance_id=iid, last_error="")
                    r = self._slot_row(r["slot"])
                if inst:
                    owned_ids.add(int(inst["id"]))
                    ssh_host = str(inst.get("ssh_host") or r.get("ssh_host") or "")
                    ssh_port = int(inst.get("ssh_port") or r.get("ssh_port") or 0)
                    dph = float(inst.get("dph_total") or r.get("dph") or 0)
                    if ssh_host != r.get("ssh_host") or ssh_port != r.get("ssh_port") or abs(dph - float(r.get("dph") or 0)) > 0.001:
                        self._save_slot(r["slot"], ssh_host=ssh_host, ssh_port=ssh_port, dph=dph)
                        r = self._slot_row(r["slot"])
                    # Enforce active hard_budget_usd cap on live slots
                    open_res = self.hub.s.one(
                        "SELECT * FROM vast_budget_reservations WHERE instance_id=? AND status='reserved_open' ORDER BY id DESC LIMIT 1",
                        (int(inst["id"]),),
                    )
                    if open_res and open_res.get("hard_budget_usd"):
                        accrued = _accrued_reservation_usd(open_res, now_ep=now_ep, include_teardown=True)
                        settled_prior = sum(
                            float(x["settled_usd"] or 0.0) for x in self.hub.s.q(
                                "SELECT settled_usd FROM vast_budget_reservations WHERE project=? AND item_key=? AND status='settled'",
                                (open_res["project"], open_res["item_key"]),
                            )
                        )
                        if settled_prior + accrued >= float(open_res["hard_budget_usd"]):
                            self._destroy_slot(
                                r, f"hard_budget_usd cap reached (${settled_prior + accrued:.2f}/${open_res['hard_budget_usd']:.2f})",
                            )
                            continue
                elif r["state"] == "creating":
                    # Clean show_instances() confirmed 0 live instances matching pending create label
                    is_canary = False
                    if r.get("queue_item_id") and r.get("project"):
                        try:
                            cur_it = queues.show(self.hub.s, r["project"], r["queue_item_id"])
                            is_canary = bool((cur_it.get("payload") or {}).get("single_rental_canary")) or int(cur_it.get("max_attempts") or 1) <= 1
                            queues.transition(
                                self.hub.s, r["project"], cur_it["id"], "fail" if is_canary else "release",
                                {"error": f"pending create label {r.get('label')} confirmed absent on provider",
                                 "note": f"pending create label {r.get('label')} confirmed absent on provider",
                                 "requeue": False},
                                actor=f"vast-slot-{r['slot']}",
                            )
                        except Exception:
                            pass
                    if r.get("label"):
                        self._settle_reservations_for(label=r["label"], status="released", zero_bill=True)
                    self._clear_slot(r["slot"], err=f"pending create {r.get('label')} confirmed absent")
                    continue
                elif r["state"] in ("booting", "running", "idle_warm", "destroy_retry"):
                    # Instance vanished externally
                    if iid:
                        self._settle_reservations_for(instance_id=iid, status="settled")
                    if r.get("queue_item_id") and r.get("project"):
                        try:
                            cur_it = queues.show(self.hub.s, r["project"], r["queue_item_id"])
                            is_canary = bool((cur_it.get("payload") or {}).get("single_rental_canary")) or int(cur_it.get("max_attempts") or 1) <= 1
                            queues.transition(
                                self.hub.s, r["project"], r["queue_item_id"], "fail",
                                {"error": f"Vast instance {iid} disappeared", "requeue": not is_canary},
                                actor=f"vast-slot-{r['slot']}",
                            )
                        except Exception:
                            pass
                    self._stop_slot_proc(r["slot"])
                    self._clear_slot(r["slot"], err=f"instance {iid} gone")
                    continue

                # Destroy retry / HALT / TTL expiry
                if r["state"] == "destroy_retry":
                    self._destroy_slot(r, "retry destroy")
                    continue
                if halted:
                    self._destroy_slot(r, "HALT raised")
                    continue
                if r.get("ttl_until") and epoch(r["ttl_until"]) <= now_ep:
                    self._destroy_slot(r, f"hard TTL expired ({r['ttl_until']})")
                    continue

                # Booting -> check if item was cancelled/terminated while booting; else wait for SSH -> launch
                if r["state"] == "booting":
                    age = now_ep - epoch(r.get("created_at"))
                    if age > cfg["boot_timeout_s"]:
                        self._destroy_slot(r, f"boot timeout ({cfg['boot_timeout_s']}s)")
                        continue
                    if r.get("queue_item_id") and r.get("project"):
                        try:
                            cur_it = queues.show(self.hub.s, r["project"], r["queue_item_id"])
                            if cur_it["state"] not in ("claimed", "running", "queued"):
                                # Item was cancelled/paused/done while booting: clear assignment so zero-idle kill or reassignment runs immediately
                                self._save_slot(r["slot"], state="idle_warm", project="", queue_item_id=None,
                                                task_title="", idle_since=now())
                                continue
                        except Exception:
                            self._save_slot(r["slot"], state="idle_warm", project="", queue_item_id=None,
                                            task_title="", idle_since=now())
                            continue
                    if inst and str(inst.get("actual_status") or "").lower() == "running" and self.ssh_probe(r["ssh_host"], r["ssh_port"]):
                        if r.get("queue_item_id") and r.get("project"):
                            try:
                                it = queues.show(self.hub.s, r["project"], r["queue_item_id"])
                                self._launch_task_on_slot(r, it, cfg)
                            except Exception as e:
                                self._save_slot(r["slot"], state="idle_warm", idle_since=now(), last_error=str(e))
                        else:
                            self._save_slot(r["slot"], state="idle_warm", idle_since=now())

                # Running -> heartbeat queue lease; on restart recover incomplete launches (task_pid=NULL) or exited detached workers
                elif r["state"] == "running":
                    tpid = r.get("task_pid")
                    if r["slot"] not in self._procs:
                        if not tpid:
                            # Interrupted after persisting state='running' before worker Popen recorded task_pid -> immediate teardown
                            self._destroy_slot(r, "incomplete launch: missing worker after restart")
                            continue
                        if not _pid_alive(tpid):
                            is_release = False
                            if r.get("queue_item_id") and r.get("project"):
                                try:
                                    cur_it = queues.show(self.hub.s, r["project"], r["queue_item_id"])
                                    p_it = cur_it.get("payload") or {}
                                    is_release = bool(p_it.get("release_on_exit")) or (
                                        bool(p_it.get("single_rental_canary")) and not bool(p_it.get("warm_handoff"))
                                    )
                                    if cur_it["state"] in ("claimed", "running"):
                                        queues.transition(
                                            self.hub.s, r["project"], cur_it["id"], "done",
                                            {"result_path": r.get("task_log") or "",
                                             "summary": f"detached vast slot {r['slot']} task_pid {tpid} exited after hub restart"},
                                            actor=f"vast-slot-{r['slot']}",
                                        )
                                except Exception:
                                    pass
                            if is_release:
                                self._destroy_slot(r, f"detached worker {tpid} exited (release_on_exit/canary)")
                            else:
                                self._save_slot(r["slot"], state="idle_warm", project="", queue_item_id=None,
                                                task_title="", task_pid=None, idle_since=now())
                            continue
                    if r.get("queue_item_id") and r.get("project"):
                        try:
                            cur_it = queues.show(self.hub.s, r["project"], r["queue_item_id"])
                            sp_it = _task_spec(cur_it, cfg)
                            hb_lease = int(sp_it["hard_ttl_s"]) if sp_it.get("hard_ttl_s") else int(cfg["hard_ttl_min"] * 60)
                            queues.transition(self.hub.s, r["project"], r["queue_item_id"], "heartbeat",
                                              {"lease_s": hb_lease}, actor=f"vast-slot-{r['slot']}")
                        except Exception:
                            pass

            # Automatic orphan reaper: ANY live `sb-vast-*` instance not matching a tracked owned slot is destroyed
            for iid, inst in live_by_id.items():
                lbl = str(inst.get("label") or "")
                if iid not in owned_ids and lbl.startswith(LABEL_PREFIX):
                    ok = False
                    try:
                        ok = bool(self.driver.destroy_instance(iid))
                    except Exception as e:
                        self._last_error = str(e)
                    _audit("orphan_owned_destroy", instance_id=iid, label=lbl, ok=ok)

            # Reconcile any orphaned open budget reservations (e.g. after restart) whose instance is no longer live
            for ores in self.hub.s.q("SELECT * FROM vast_budget_reservations WHERE status IN ('reserved_open','reserved_teardown_pending')"):
                oiid = ores.get("instance_id")
                olbl = ores.get("label") or ""
                if oiid and int(oiid) not in live_by_id:
                    self._settle_reservations_for(instance_id=oiid, status="settled")
                elif not oiid and olbl and olbl not in live_by_label:
                    # Only release if no slot is still actively in state='creating' with this label
                    still_creating = self.hub.s.one("SELECT slot FROM vast_slots WHERE state='creating' AND label=?", (olbl,))
                    if not still_creating:
                        self._settle_reservations_for(label=olbl, status="released", zero_bill=True)

            # Record external (non-chainer) live Vast instances so UI shows them, slot cap respects them, and orphan watchdog checks them
            self._external_instances = [
                {"id": int(x["id"]), "gpu_name": x.get("gpu_name") or "", "num_gpus": int(x.get("num_gpus") or 1),
                 "dph": float(x.get("dph_total") or 0), "state": x.get("actual_status") or "",
                 "label": x.get("label") or "", "gpu_util": float(x.get("gpu_util") or 0),
                 "ssh_host": str(x.get("ssh_host") or ""), "ssh_port": int(x.get("ssh_port") or 0),
                 "start_date": float(x.get("start_date") or 0)}
                for iid, x in live_by_id.items() if iid not in owned_ids and not str(x.get("label") or "").startswith(LABEL_PREFIX)
            ]
            self._check_external_orphans(cfg, now_ep)

            credit_low = self._credit_usd is not None and self._credit_usd < cfg["min_credit_usd"]
            runnable = _runnable_vast_items(self.hub.s, cfg) if (cfg["enabled"] and not halted and not credit_low) else []

            # Chain compatible runnable work onto idle_warm slots first; tear down idle slots if none or OFF/credit_low
            for r in self._all_slots():
                if r["state"] != "idle_warm":
                    continue
                if not cfg["enabled"] or halted or credit_low:
                    self._destroy_slot(r, "chainer off" if not cfg["enabled"] else ("credit floor" if credit_low else "HALT"))
                    continue
                matched = next((it for it in runnable if is_compatible(r, it, cfg)), None)
                if matched:
                    claimed = queues.claim(self.hub.s, matched["project"], actor=f"vast-slot-{r['slot']}",
                                           pool=matched["pool"], item_id=matched["id"], lease_s=int(cfg["hard_ttl_min"] * 60))
                    if claimed:
                        runnable = [x for x in runnable if x["id"] != matched["id"]]
                        if r.get("ssh_host") and r.get("ssh_port") and self.ssh_probe(r["ssh_host"], r["ssh_port"]):
                            self._launch_task_on_slot(r, claimed, cfg)
                        else:
                            self._save_slot(r["slot"], state="booting", project=claimed["project"],
                                            queue_item_id=claimed["id"], task_title=claimed["title"][:120], idle_since=None)
                        continue
                idle_s = now_ep - epoch(r.get("idle_since") or r.get("updated_at"))
                if not cfg["warm_standby"] and idle_s >= cfg["idle_teardown_s"]:
                    self._destroy_slot(r, f"no compatible vast work for {int(idle_s)}s")

            # Rent new slots ONLY if enabled, not halted, credit >= floor, and runnable vast work exists
            if cfg["enabled"] and not halted and not credit_low and runnable:
                active_owned = [r for r in self._all_slots() if r["state"] != "empty"]
                total_active = len(active_owned) + len(self._external_instances)
                current_spend = sum(float(r.get("dph") or 0) for r in active_owned) + sum(
                    float(e.get("dph") or 0) for e in self._external_instances
                )
                offer_cache = {}
                used_offers = {int(r["offer_id"]) for r in active_owned if r.get("offer_id")}
                for it in list(runnable):
                    if total_active >= cfg["max_slots"]:
                        break
                    slot = self._free_slot_num(cfg["max_slots"])
                    if slot is None:
                        break
                    ok, note = self._rent_for_item(slot, it, cfg, current_spend, offer_cache=offer_cache, used_offers=used_offers)
                    if ok:
                        total_active += 1
                        sr = self._slot_row(slot)
                        current_spend += float((sr or {}).get("dph") or 0)
                    else:
                        self._last_error = note
                        if "cap reached" in note:
                            break

            return self.status()

    def _check_external_orphans(self, cfg, now_ep):
        """Watchdog for external (non-chainer) live Vast instances with zero active local sb driver jobs.
        Skips freshly booting/loading VMs (<5 min old), requires explicit instance/label/agent/task-id match before
        attributing a stopped/failed driver job, and pages owner + Lead + Owner Inbox after external_orphan_min."""
        live_ids = {int(e["id"]) for e in self._external_instances}
        for old_id in list(self._ext_first_seen):
            if old_id not in live_ids:
                self._ext_first_seen.pop(old_id, None)
        for old_id in list(self._ext_orphan_since):
            if old_id not in live_ids:
                self._ext_orphan_since.pop(old_id, None)
                self._ext_idle_since.pop(old_id, None)
        if not self._external_instances:
            self._ext_orphans = []
            return

        running_jobs = [dict(r) for r in self.hub.s.q(
            "SELECT id, name, project, agent, argv, host, state, started_at FROM jobs WHERE state='running'"
        )]
        recent_rows = [dict(r) for r in self.hub.s.q(
            "SELECT id, name, project, agent, argv, host, state, reason, finished_at FROM jobs "
            "WHERE state IN ('stopped','failed','finished') AND finished_at IS NOT NULL "
            "ORDER BY finished_at DESC LIMIT 40"
        )]
        recent_jobs = [r for r in recent_rows if r.get("finished_at") and (now_ep - epoch(r["finished_at"])) <= 1800]

        def _explicit_match(job, ext):
            hay = f"{job.get('name') or ''} {job.get('argv') or ''}"
            hay_lo = hay.lower()
            if str(ext["id"]) in hay:
                return True
            if ext.get("ssh_host") and ext["ssh_host"] in hay:
                return True
            lbl = (ext.get("label") or "").strip().lower()
            if len(lbl) >= 3:
                if lbl in hay_lo:
                    return True
                ag = (job.get("agent") or "").strip().lower()
                if ag and len(ag) >= 3 and ag in lbl:
                    return True
                lbl_nums = set(re.findall(r"(?<!\d)\d{4,6}(?!\d)", lbl))
                if lbl_nums and (lbl_nums & set(re.findall(r"(?<!\d)\d{4,6}(?!\d)", hay_lo))):
                    return True
            return False

        def _vast_driver_match(job):
            hay = f"{job.get('name') or ''} {job.get('argv') or ''}".lower()
            return "vast" in hay

        orphans = []
        orphan_min_thresh = float(cfg.get("external_orphan_min", 15))
        min_dph = float(cfg.get("external_orphan_min_dph", 1.0))
        max_idle_min = float(cfg.get("external_max_idle_min", 0))
        max_wall_h = float(cfg.get("external_max_wall_hours", 0.0))

        for ext in self._external_instances:
            iid = int(ext["id"])
            dph = float(ext.get("dph") or 0.0)
            gutil = float(ext.get("gpu_util") or 0.0)
            lbl = (ext.get("label") or "").strip()
            ext_state = str(ext.get("state") or "").strip().lower()
            seen_ts = self._ext_first_seen.setdefault(iid, now_ep)
            start_ep = float(ext.get("start_date") or 0.0)
            age_s = min(now_ep - seen_ts, (now_ep - start_ep) if start_ep > 1e9 else (now_ep - seen_ts))
            if ext_state in ("loading", "creating", "starting", "scheduling") and age_s < 300.0:
                self._ext_orphan_since.pop(iid, None)
                self._ext_idle_since.pop(iid, None)
                continue

            explicit_running = [j for j in running_jobs if _explicit_match(j, ext)]
            recent_explicit = next((j for j in recent_jobs if _explicit_match(j, ext)), None)
            generic_running = [j for j in running_jobs if _vast_driver_match(j)]
            has_driver = bool(explicit_running) or (
                bool(generic_running) and not (recent_explicit and recent_explicit["state"] in ("stopped", "failed"))
            )
            if has_driver:
                self._ext_orphan_since.pop(iid, None)
                self._ext_idle_since.pop(iid, None)
                continue

            first_ts = self._ext_orphan_since.setdefault(iid, now_ep)
            orphan_min = (now_ep - first_ts) / 60.0
            if gutil < 5.0:
                idle_ts = self._ext_idle_since.setdefault(iid, now_ep)
                idle_min = (now_ep - idle_ts) / 60.0
            else:
                self._ext_idle_since.pop(iid, None)
                idle_min = 0.0

            wall_h = ((now_ep - start_ep) / 3600.0) if start_ep > 1e9 else 0.0
            driver_died = bool(recent_explicit and recent_explicit["state"] in ("stopped", "failed"))
            over_wall = bool(max_wall_h > 0 and wall_h >= max_wall_h)
            should_alert = driver_died or over_wall or (
                orphan_min >= orphan_min_thresh and (dph >= min_dph or (dph > 0 and gutil < 5.0))
            )
            if not should_alert:
                continue

            owner_agent = (recent_explicit or {}).get("agent")
            project = (recent_explicit or {}).get("project")
            if not owner_agent and lbl and self.hub.s.agent(lbl):
                owner_agent = lbl
                project = project or self.hub.s.agent(lbl).get("project")

            targets = []
            for cand in (
                owner_agent if owner_agent not in (None, "owner", "system", "autopilot") else None,
                (self.hub.lead_of(project) if project and hasattr(self.hub, "lead_of") else None),
                (cfg.get("notify_agent") if not owner_agent and not project else None),
            ):
                if cand and cand not in targets:
                    a = self.hub.s.agent(cand)
                    if a and not a.get("gone") and not a.get("paused"):
                        targets.append(cand)

            why_bits = []
            if driver_died:
                why_bits.append(f"driver job {recent_explicit['id']} ({recent_explicit.get('name')}) {recent_explicit['state']}: {recent_explicit.get('reason') or 'ended'}")
            else:
                why_bits.append(f"0 active local sb jobs for {int(orphan_min)} min")
            if over_wall:
                why_bits.append(f"wall time {wall_h:.1f}h >= cap {max_wall_h:g}h")

            rec = {
                "id": iid, "gpu_name": ext.get("gpu_name") or "", "num_gpus": ext.get("num_gpus") or 1,
                "dph": round(dph, 3), "gpu_util": round(gutil, 1), "label": lbl,
                "orphan_min": round(orphan_min, 1), "idle_min": round(idle_min, 1),
                "driver_died": driver_died, "owner_agent": owner_agent, "project": project,
                "reason": "; ".join(why_bits),
            }
            orphans.append(rec)

            if max_idle_min > 0 and idle_min >= max_idle_min:
                ok = False
                try:
                    ok = bool(self.driver.destroy_instance(iid))
                except Exception as e:
                    self._last_error = str(e)
                _audit("external_orphan_auto_destroy", instance_id=iid, dph=dph, idle_min=round(idle_min, 1), ok=ok)
                msg = (f"Orphaned Vast instance {iid} ({ext.get('num_gpus', 1)}x {ext.get('gpu_name')}, ${dph:.2f}/h) "
                       f"was idle (<5% GPU, 0 active sb jobs) for {int(idle_min)} min >= cap {int(max_idle_min)} min -> "
                       f"{'DESTROYED' if ok else 'DESTROY FAILED (check vastai manually!)'}.")
                if hasattr(self.hub, "notify"):
                    self.hub.notify(owner_agent, msg, kind="vast", level="info", project=project or "switchboard",
                                    idem=f"vast-ext-destroy:{iid}:{int(now_ep // 600)}")
                for aid in targets:
                    try:
                        self.hub.s.enqueue(aid, f"[VAST ORPHAN AUTO-DESTROY] {msg}", frm="system",
                                           idem=f"vast-ext-destroy-wake:{iid}:{int(now_ep // 600)}:{aid}")
                    except Exception:
                        pass
                continue

            bucket = int(now_ep // 1800)
            action_hint = (
                f"Inspect or destroy (`vastai destroy instance {iid}`) to stop rent burn."
                if owner_agent else
                f"Verify owning agent before destroying (`vastai show instances` / instance {iid})."
            )
            msg = (f"Orphaned live Vast instance {iid} ({ext.get('num_gpus', 1)}x {ext.get('gpu_name')}, "
                   f"${dph:.2f}/h, GPU util={gutil:.0f}%" + (f", label={lbl}" if lbl else "") + "): "
                   + "; ".join(why_bits) + ". " + action_hint)
            if hasattr(self.hub, "notify"):
                self.hub.notify(owner_agent, msg, kind="vast", level="info", project=project or "switchboard",
                                idem=f"vast-ext-orphan:{iid}:{bucket}")
            woken = []
            for aid in targets:
                try:
                    self.hub.s.enqueue(aid, f"[ORPHANED VAST INSTANCE] {msg}", frm="system",
                                       idem=f"vast-ext-orphan-wake:{iid}:{bucket}:{aid}")
                    woken.append(aid)
                except Exception:
                    pass
            _audit("external_orphan_alert", instance_id=iid, dph=dph, gpu_util=gutil,
                   orphan_min=round(orphan_min, 1), driver_died=driver_died, woken=woken)

        self._ext_orphans = orphans

    def toggle(self, enabled, destroy_now=False):
        cfg = set_settings(self.hub.s, {"enabled": bool(enabled)})
        if not cfg["enabled"] and destroy_now:
            with self._lock:
                for r in self._all_slots():
                    if r["state"] != "empty":
                        self._destroy_slot(r, "owner toggled OFF (--destroy)")
        return self.status()

    def destroy_target(self, target, reason="owner requested destroy"):
        with self._lock:
            t = int(target)
            row = self._slot_row(t)
            if not row or row["state"] == "empty":
                row = self.hub.s.one("SELECT * FROM vast_slots WHERE instance_id=?", (t,))
            if not row or row["state"] == "empty":
                raise LookupError(f"no owned Vast slot or instance matching {target!r}")
            ok = self._destroy_slot(row, reason)
            return {"ok": ok, "slot": row["slot"], "instance_id": row.get("instance_id"), "status": self.status()}

    def status(self):
        init(self.hub.s)
        cfg = settings(self.hub.s)
        halted = bool(hosts.halt_state(self.hub))
        slots_by_num = {r["slot"]: r for r in self._all_slots()}
        slots = []
        for n in range(1, cfg["max_slots"] + 1):
            r = slots_by_num.get(n)
            slots.append(r if r else {"slot": n, "state": "empty", "instance_id": None, "gpu_name": "",
                                      "num_gpus": 0, "vram_gb": 0, "dph": 0, "project": "", "queue_item_id": None,
                                      "task_title": "", "last_error": ""})
        owned_active = [s for s in slots if s["state"] != "empty"]
        total_dph = round(
            sum(float(s.get("dph") or 0) for s in owned_active)
            + sum(float(e.get("dph") or 0) for e in self._external_instances),
            3,
        )
        runnable = _runnable_vast_items(self.hub.s, cfg)
        credit_low = self._credit_usd is not None and self._credit_usd < cfg["min_credit_usd"]
        mode = "halted" if halted else ("credit_floor" if (cfg["enabled"] and credit_low) else ("on" if cfg["enabled"] else "off"))
        open_res = self.hub.s.q(
            "SELECT id, project, queue_item_id, item_key, slot, instance_id, status, hard_budget_usd, reserved_usd, started_at "
            "FROM vast_budget_reservations WHERE status IN ('reserved_open','reserved_teardown_pending') ORDER BY id DESC"
        )
        return {
            "enabled": cfg["enabled"],
            "mode": mode,
            "halted": halted,
            "credit_usd": round(self._credit_usd, 2) if self._credit_usd is not None else None,
            "credit_low": credit_low,
            "active_slots": len(owned_active) + len(self._external_instances),
            "owned_slots": len(owned_active),
            "max_slots": cfg["max_slots"],
            "total_dph": total_dph,
            "queued_vast": len(runnable),
            "open_reservations": open_res,
            "reserved_usd_total": round(sum(float(x.get("reserved_usd") or 0.0) for x in open_res), 4),
            "slots": slots,
            "external_instances": list(self._external_instances),
            "external_orphans": list(self._ext_orphans),
            "presets": list(GPU_PRESETS.keys()),
            "settings": cfg,
            "last_poll_at": iso_from_epoch(self._last_poll_at) if self._last_poll_at else None,
            "last_error": self._last_error,
        }
