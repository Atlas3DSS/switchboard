"""Break-Glass Browser / Egress Seal: host-scoped blind-window state, structured allowlist, periodic OS/browser
witness checks, black-with-green break-glass interstitial, and append-only SHA-256 hash-chained audit ledger
(`SEAL_ARMED`, `SEAL_WITNESS`, `SEAL_TAMPER_DETECTED`, `SEAL_BROKEN`, `SEAL_RELEASED`, `SEAL_AUTO_EXPIRED`).

Receipts always carry `certifies_zero_unknowns: False` (host-scoped telemetry only; never certifies
external physical devices or out-of-band root actions).
"""
import hashlib
import html
import json
import os
import shutil
import subprocess
import threading
import time
import uuid

from .store import STATE, epoch, iso_from_epoch, now

_SEAL_LOCK = threading.RLock()

SETTING_KEY = "blind_seal"
GENESIS_HASH = "0" * 64
DEFAULT_TTL_S = 4 * 3600
MAX_TTL_S = 24 * 3600
WITNESS_INTERVAL_S = 15.0
DEFAULT_PORTS = sorted({8802} | {int(p) for p in os.environ.get("SB_SEAL_ALLOW_PORTS", "").split(",") if p.strip().isdigit()})
DEFAULT_HOSTS = ["127.0.0.1", "localhost", "::1"]
INTERSTITIAL_SPEC = {
    "background": "#000000",
    "button_color": "#22c55e",
    "button_text": "If you break the seal, we will write it down",
}
OUT_OF_SCOPE_VECTORS = [
    "separate physical devices (phones, tablets, other hosts)",
    "non-browser CLI tools unless kernel cgroupv2 slice isolation is armed",
    "owner root-level bypasses outside the witness check cadence",
]


def default_allowlist():
    ports = sorted(set(DEFAULT_PORTS) | {8802})
    hosts = sorted({str(h).strip().lower() for h in DEFAULT_HOSTS if str(h).strip()} | {"127.0.0.1", "localhost"})
    origins = sorted({f"http://{h}:{p}" for p in ports for h in ("127.0.0.1", "localhost")})
    return {"origins": origins, "ports": ports, "hosts": hosts}


def _normalize_allowlist(raw):
    """Normalize allowlist dict ({origins, ports, hosts}) or list of host:port / origin strings."""
    base = default_allowlist()
    if raw is None:
        return base
    if isinstance(raw, dict):
        ports = sorted({int(p) for p in (raw.get("ports") if raw.get("ports") is not None else base["ports"])} | {8802})
        hosts = sorted({str(h).strip().lower() for h in (raw.get("hosts") if raw.get("hosts") is not None else base["hosts"]) if str(h).strip()} | {"127.0.0.1", "localhost"})
        origins = sorted({str(o).strip().rstrip("/") for o in (raw.get("origins") if raw.get("origins") is not None else base["origins"]) if str(o).strip()} | {"http://127.0.0.1:8802", "http://localhost:8802"})
        return {"origins": origins, "ports": ports, "hosts": hosts}
    # Flat list of host:port or full origins
    origins = set(base["origins"])
    ports = set(base["ports"])
    hosts = set(base["hosts"])
    for item in raw:
        s = str(item).strip()
        if not s:
            continue
        if s.startswith(("http://", "https://")):
            origins.add(s.rstrip("/"))
        elif ":" in s:
            h, _, p = s.rpartition(":")
            if h:
                hosts.add(h.lower())
            if p.isdigit():
                ports.add(int(p))
            origins.add(f"http://{s}")
        else:
            hosts.add(s.lower())
    return {"origins": sorted(origins), "ports": sorted(ports), "hosts": sorted(hosts)}


def ledger_path():
    base = os.path.expanduser(os.environ.get("SB_STATE", STATE))
    os.makedirs(base, mode=0o700, exist_ok=True)
    return os.path.join(base, "seal_ledger.jsonl")


def witness_bin():
    for cand in (
        os.environ.get("SB_SEAL_WITNESS"),
        shutil.which("sb-seal-witness"),
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_entries(limit=None):
    p = ledger_path()
    if not os.path.isfile(p):
        return []
    out = []
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"corrupt": True, "raw": line[:200]})
    return out[-limit:] if limit else out


def verify_chain():
    """Verify SHA-256 prev_hash -> entry_hash linkage across the entire seal ledger."""
    entries = read_entries()
    prev = GENESIS_HASH
    for i, ent in enumerate(entries):
        if ent.get("corrupt"):
            return {"valid": False, "length": len(entries), "head_hash": prev, "error": f"corrupt JSON at seq {i + 1}"}
        if ent.get("prev_hash") != prev:
            return {"valid": False, "length": len(entries), "head_hash": prev, "error": f"prev_hash mismatch at seq {i + 1}"}
        body = {k: v for k, v in ent.items() if k != "entry_hash"}
        expect = _sha256(_canon(body))
        if ent.get("entry_hash") != expect:
            return {"valid": False, "length": len(entries), "head_hash": prev, "error": f"entry_hash mismatch at seq {i + 1}"}
        prev = expect
    return {"valid": True, "length": len(entries), "head_hash": prev, "error": None}


def _append(store, kind, payload):
    with store.lock:
        p = ledger_path()
        entries = read_entries()
        prev = GENESIS_HASH
        seq = 1
        if entries and not entries[-1].get("corrupt") and entries[-1].get("entry_hash"):
            prev = entries[-1]["entry_hash"]
            seq = int(entries[-1].get("seq") or len(entries)) + 1
        body = {
            "seq": seq,
            "ts": now(),
            "event": kind,
            "prev_hash": prev,
            "certifies_zero_unknowns": False,
            **(payload or {}),
        }
        ent = {**body, "entry_hash": _sha256(_canon(body))}
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(_canon(ent) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return ent


def _state(store):
    st = store.setting(SETTING_KEY)
    if isinstance(st, dict):
        return dict(st)
    al = default_allowlist()
    return {"state": "idle", "active": False, "allowlist": al, "allowlist_sha256": _sha256(_canon(al))}


def status(store):
    st = _state(store)
    ch = verify_chain()
    recent = read_entries(limit=20)
    al = _normalize_allowlist(st.get("allowlist"))
    state_str = st.get("state") or ("armed" if st.get("active") else "idle")
    active = state_str == "armed"
    return {
        "state": state_str,
        "active": active,
        "seal_id": st.get("seal_id"),
        "armed_at": st.get("armed_at"),
        "expires_at": st.get("expires_at"),
        "armed_by": st.get("armed_by"),
        "note": st.get("note") or "",
        "allowlist": al,
        "allowlist_sha256": st.get("allowlist_sha256") or _sha256(_canon(al)),
        "enforcement_tier": st.get("enforcement_tier") or "browser_policy_plus_os_witness",
        "policy_sha256": st.get("expected_policy_sha256"),
        "ruleset_sha256": st.get("expected_ruleset_sha256"),
        "witness_count": int(st.get("witness_count") or 0),
        "mismatch_count": int(st.get("mismatch_count") or 0),
        "last_witness": st.get("last_witness"),
        "last_witness_at": st.get("last_witness_at"),
        "tamper_detected": bool(st.get("tamper_detected")),
        "broken_at": st.get("broken_at"),
        "broken_reason": st.get("broken_reason"),
        "interstitial": dict(INTERSTITIAL_SPEC),
        "chain_head_hash": ch["head_hash"],
        "chain_len": ch["length"],
        "chain": ch,
        "recent_events": recent,
        "ledger_path": ledger_path(),
        "witness_bin": witness_bin(),
        "certifies_zero_unknowns": False,
    }


def run_witness_probe(store, source="hub-witness"):
    """Invoke the configured OS seal witness binary (`SB_SEAL_WITNESS` or `sb-seal-witness --json`) if installed."""
    wb = witness_bin()
    if not wb:
        return None
    try:
        r = subprocess.run([wb, "--json"], capture_output=True, text=True, timeout=8)
        if r.returncode != 0 or not r.stdout.strip():
            return witness(store, mismatches_extra=[f"witness exited {r.returncode}"], source=source)
        doc = json.loads(r.stdout)
        return witness(
            store,
            policy_sha256=doc.get("policy_sha256"),
            ruleset_sha256=doc.get("ruleset_sha256"),
            unsealed_browsers=doc.get("unsealed_browsers"),
            non_allowlisted_sockets=doc.get("non_allowlisted_sockets"),
            main_pid=doc.get("main_pid"),
            mismatches_extra=doc.get("mismatches"),
            source=source,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return witness(store, mismatches_extra=[f"witness probe error: {e}"], source=source)


def arm(store, *, ttl_s=None, ttl_minutes=None, allowlist=None, note="", reason="", actor="owner",
        policy_sha256=None, ruleset_sha256=None, run_probe=True):
    if ttl_s is not None:
        ttl = max(60, min(int(ttl_s), MAX_TTL_S))
    elif ttl_minutes is not None:
        ttl = max(60, min(int(float(ttl_minutes) * 60), MAX_TTL_S))
    else:
        ttl = DEFAULT_TTL_S
    al = _normalize_allowlist(allowlist)
    ahash = _sha256(_canon(al))
    sid = f"seal-{time.strftime('%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    t0 = time.time()
    t1 = t0 + ttl
    note_txt = (note or reason or "").strip()[:300]
    with _SEAL_LOCK:
        st = {
            "state": "armed",
            "active": True,
            "seal_id": sid,
            "armed_at": iso_from_epoch(t0),
            "expires_at": iso_from_epoch(t1),
            "armed_by": actor or "owner",
            "note": note_txt,
            "allowlist": al,
            "allowlist_sha256": ahash,
            "enforcement_tier": "browser_policy_plus_os_witness",
            "expected_policy_sha256": policy_sha256 or None,
            "expected_ruleset_sha256": ruleset_sha256 or None,
            "expected_main_pid": None,
            "witness_count": 0,
            "mismatch_count": 0,
            "last_witness": None,
            "last_witness_at": None,
            "tamper_detected": False,
            "broken_at": None,
            "broken_reason": None,
            "certifies_zero_unknowns": False,
        }
        store.set_setting(SETTING_KEY, st)
        ent = _append(store, "SEAL_ARMED", {
            "seal_id": sid,
            "actor": st["armed_by"],
            "t0": st["armed_at"],
            "t1": st["expires_at"],
            "note": note_txt,
            "allowlist": al,
            "allowlist_sha256": ahash,
            "enforcement_tier": st["enforcement_tier"],
            "expected_policy_sha256": st["expected_policy_sha256"],
            "expected_ruleset_sha256": st["expected_ruleset_sha256"],
        })
    if run_probe:
        run_witness_probe(store, source="arm-baseline")
    return {"ok": True, "event": ent, "status": status(store)}


def break_glass(store, *, reason="owner clicked break-glass button", actor="owner",
                source="interstitial", blocked_url=""):
    with _SEAL_LOCK:
        st = _state(store)
        sid = st.get("seal_id") or "none"
        was_active = st.get("state") == "armed" or bool(st.get("active"))
        ts = now()
        st["state"] = "broken"
        st["active"] = False
        st["broken_at"] = ts
        st["broken_reason"] = (reason or "break-glass")[:300]
        store.set_setting(SETTING_KEY, st)
        ent = _append(store, "SEAL_BROKEN", {
            "seal_id": sid,
            "was_active": was_active,
            "actor": actor or "owner",
            "source": (source or "interstitial")[:80],
            "reason": st["broken_reason"],
            "blocked_url": (blocked_url or "")[:300],
            "witness_count": int(st.get("witness_count") or 0),
            "mismatch_count": int(st.get("mismatch_count") or 0),
        })
    return {"ok": True, "event": ent, "status": status(store)}


def disarm(store, *, reason="blind window completed", actor="owner", run_probe=True):
    st_pre = _state(store)
    if run_probe and (st_pre.get("state") == "armed" or st_pre.get("active")):
        run_witness_probe(store, source="disarm-final")
    with _SEAL_LOCK:
        st = _state(store)
        sid = st.get("seal_id") or "none"
        was_active = st.get("state") == "armed" or bool(st.get("active"))
        mismatches = int(st.get("mismatch_count") or 0)
        intact = was_active and not st.get("tamper_detected") and mismatches == 0 and not st.get("broken_at")
        st["state"] = "idle"
        st["active"] = False
        store.set_setting(SETTING_KEY, st)
        ent = _append(store, "SEAL_RELEASED", {
            "seal_id": sid,
            "was_active": was_active,
            "actor": actor or "owner",
            "reason": (reason or "blind window completed")[:300],
            "intact": intact,
            "witness_count": int(st.get("witness_count") or 0),
            "mismatch_count": mismatches,
            "tamper_detected": bool(st.get("tamper_detected")),
        })
    return {"ok": True, "intact": intact, "event": ent, "status": status(store)}


# Alias for callers using release()
release = disarm


def witness(store, *, policy_sha256=None, ruleset_sha256=None, unsealed_browsers=None,
            non_allowlisted_sockets=None, main_pid=None, mismatches_extra=None, source="witness"):
    """Record a periodic witness check; mismatches against expected hashes or rogue processes append SEAL_TAMPER_DETECTED."""
    with _SEAL_LOCK:
        st = _state(store)
        if not (st.get("state") == "armed" or st.get("active")):
            return {"ok": True, "active": False, "tamper": False, "event": None}
        mismatches = [str(m) for m in (mismatches_extra or []) if str(m).strip()]
        if policy_sha256:
            if not st.get("expected_policy_sha256"):
                st["expected_policy_sha256"] = policy_sha256
            elif st["expected_policy_sha256"] != policy_sha256:
                mismatches.append(f"policy_sha256 changed ({st['expected_policy_sha256'][:12]} -> {policy_sha256[:12]})")
        if ruleset_sha256:
            if not st.get("expected_ruleset_sha256"):
                st["expected_ruleset_sha256"] = ruleset_sha256
            elif st["expected_ruleset_sha256"] != ruleset_sha256:
                mismatches.append(f"ruleset_sha256 changed ({st['expected_ruleset_sha256'][:12]} -> {ruleset_sha256[:12]})")
        if main_pid is not None:
            if st.get("expected_main_pid") is None:
                st["expected_main_pid"] = int(main_pid)
            elif int(st["expected_main_pid"]) != int(main_pid):
                mismatches.append(f"browser main_pid changed ({st['expected_main_pid']} -> {int(main_pid)})")
        rogue = [str(x) for x in (unsealed_browsers or []) if str(x).strip()]
        if rogue:
            mismatches.append("unsealed browsers: " + ", ".join(rogue[:8]))
        bad_socks = [str(x) for x in (non_allowlisted_sockets or []) if str(x).strip()]
        if bad_socks:
            mismatches.append("non-allowlisted sockets: " + ", ".join(bad_socks[:8]))
        st["witness_count"] = int(st.get("witness_count") or 0) + 1
        st["last_witness_at"] = now()
        if mismatches:
            st["tamper_detected"] = True
            st["mismatch_count"] = int(st.get("mismatch_count") or 0) + 1
        obs = {
            "ts": st["last_witness_at"],
            "source": (source or "witness")[:80],
            "policy_sha256": policy_sha256,
            "ruleset_sha256": ruleset_sha256,
            "main_pid": main_pid,
            "unsealed_browsers": rogue[:8],
            "non_allowlisted_sockets": bad_socks[:8],
            "mismatches": mismatches,
            "ok": not mismatches,
        }
        st["last_witness"] = obs
        store.set_setting(SETTING_KEY, st)
        ev_kind = "SEAL_TAMPER_DETECTED" if mismatches else "SEAL_WITNESS"
        ent = _append(store, ev_kind, {
            "seal_id": st.get("seal_id"),
            "source": obs["source"],
            "policy_sha256": policy_sha256,
            "ruleset_sha256": ruleset_sha256,
            "main_pid": main_pid,
            "unsealed_browsers": rogue[:8],
            "non_allowlisted_sockets": bad_socks[:8],
            "mismatches": mismatches,
            "witness_count": st["witness_count"],
        })
    return {"ok": True, "active": True, "tamper": bool(mismatches), "mismatches": mismatches, "event": ent}


def tick(hub, now_s=None):
    """Auto-expire armed seals past expires_at and run periodic OS witness checks while armed."""
    now_s = time.time() if now_s is None else now_s
    with _SEAL_LOCK:
        st = _state(hub.s)
        if not (st.get("state") == "armed" or st.get("active")):
            return False
        if st.get("expires_at") and epoch(st["expires_at"]) <= now_s:
            st["state"] = "idle"
            st["active"] = False
            hub.s.set_setting(SETTING_KEY, st)
            _append(hub.s, "SEAL_AUTO_EXPIRED", {
                "seal_id": st.get("seal_id"),
                "expires_at": st.get("expires_at"),
                "witness_count": int(st.get("witness_count") or 0),
                "mismatch_count": int(st.get("mismatch_count") or 0),
                "tamper_detected": bool(st.get("tamper_detected")),
            })
            return True
    last_ts = getattr(hub, "_seal_witness_ts", 0.0)
    if now_s - last_ts >= WITNESS_INTERVAL_S and witness_bin():
        hub._seal_witness_ts = now_s
        run_witness_probe(hub.s, source="hub-periodic")
    return False


def receipt(store, seal_id=None):
    st = _state(store)
    sid = seal_id or st.get("seal_id")
    all_entries = read_entries()
    scoped = [e for e in all_entries if not sid or e.get("seal_id") == sid]
    events = [e.get("event") for e in scoped]
    ch = verify_chain()
    broken = "SEAL_BROKEN" in events
    tamper = "SEAL_TAMPER_DETECTED" in events
    intact = bool(scoped) and ch["valid"] and not broken and not tamper
    return {
        "seal_id": sid,
        "state": st.get("state") if sid == st.get("seal_id") else ("broken" if broken else "idle"),
        "active": bool(st.get("state") == "armed") if sid == st.get("seal_id") else False,
        "intact": intact,
        "broken": broken,
        "tamper_detected": tamper,
        "released_cleanly": "SEAL_RELEASED" in events and intact,
        "witness_samples": sum(1 for e in scoped if e.get("event") in ("SEAL_WITNESS", "SEAL_TAMPER_DETECTED")),
        "mismatch_count": sum(1 for e in scoped if e.get("event") == "SEAL_TAMPER_DETECTED"),
        "enforcement_tier": st.get("enforcement_tier") or "browser_policy_plus_os_witness",
        "scope": "host-scoped-telemetry-only",
        "certifies_zero_unknowns": False,
        "out_of_scope_vectors": list(OUT_OF_SCOPE_VECTORS),
        "chain": ch,
        "entries": scoped,
        "generated_at": now(),
    }


def interstitial_html(store, blocked_url=""):
    """Pure black (#000000) interstitial with green (#22c55e) clickable break-glass button (Owner UX spec)."""
    st = status(store)
    safe_url = html.escape((blocked_url or "").strip()[:500], quote=True)
    safe_sid = html.escape(str(st.get("seal_id") or "inactive"), quote=True)
    safe_exp = html.escape(str(st.get("expires_at") or ""), quote=True)
    active_js = "true" if st.get("active") else "false"
    btn_label = html.escape(INTERSTITIAL_SPEC["button_text"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Blind Seal Active</title>
<style>
*{{box-sizing:border-box}}
html,body{{margin:0;height:100%;background:#000000;color:#e5e7eb;font-family:system-ui,-apple-system,sans-serif;display:grid;place-items:center}}
main{{width:min(540px,92vw);text-align:center;padding:32px 24px;border:1px solid #1f2937;border-radius:12px;background:#000000}}
.tag{{display:inline-block;font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:#9ca3af;border:1px solid #374151;border-radius:999px;padding:4px 12px;margin-bottom:16px}}
h1{{margin:0 0 10px;font-size:22px;color:#ffffff}}
.meta{{font-size:13px;color:#9ca3af;margin:0 0 24px;word-break:break-all}}
button{{appearance:none;border:0;border-radius:10px;padding:16px 24px;font-size:16px;font-weight:700;cursor:pointer;background:#22c55e;color:#052e16;width:100%;transition:filter .15s}}
button:hover:not(:disabled){{filter:brightness(1.08)}}
button:disabled{{opacity:.55;cursor:default}}
.out{{margin-top:18px;font-size:12.5px;color:#86efac;min-height:18px;word-break:break-all}}
.note{{margin-top:16px;font-size:11.5px;color:#6b7280}}
</style></head>
<body><main>
<div class="tag">BLIND SEAL · {safe_sid}</div>
<h1>Browser Egress Sealed</h1>
<p class="meta">{('Blocked: ' + safe_url) if safe_url else 'External browser access is sealed during this blind window.'}{(' · expires ' + safe_exp) if safe_exp else ''}</p>
<button id="brk" type="button">{btn_label}</button>
<div id="out" class="out"></div>
<div class="note">Host-scoped audit log · certifies_zero_unknowns: false</div>
</main>
<script>
const blockedUrl = {json.dumps((blocked_url or "").strip()[:500])};
const wasActive = {active_js};
const btn = document.getElementById('brk');
const out = document.getElementById('out');
if (!wasActive) {{ out.textContent = 'Seal is not currently active.'; }}
btn.onclick = async () => {{
  btn.disabled = true;
  out.textContent = 'Recording SEAL_BROKEN in SHA-256 audit log...';
  try {{
    const r = await fetch('/api/seal/break', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{reason: 'owner clicked break-glass button', source: 'interstitial', blocked_url: blockedUrl}}),
    }});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    const h = (d.event && d.event.entry_hash || '').slice(0, 16);
    out.textContent = 'SEAL_BROKEN recorded (' + h + '…). Unlocking…';
    if (blockedUrl && /^https?:\\/\\//i.test(blockedUrl)) {{
      setTimeout(() => {{ location.href = blockedUrl; }}, 400);
    }}
  }} catch (e) {{
    out.style.color = '#f87171';
    out.textContent = 'Break-glass failed: ' + (e.message || e);
    btn.disabled = false;
  }}
}};
</script></body></html>
"""
