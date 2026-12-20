"""Deterministic Information-Control Collar for Switchboard panels.

Enforces hub-side information boundaries across four modes ordered by exact read/egress containment:
  OPEN (unredacted, raw egress) > BLIND_UI (redacted, raw egress)
  > TRIGGER_ONLY (redacted, BIT:[01] + TRIGGER:<id>) >= AIRLOCK_1BIT (redacted, BIT:[01] only)

Hard invariants (fail-closed):
- Monotonic tightening only by agents: a same-project agent may tighten a collar or enable blind mode,
  never broaden read visibility or the permitted wire grammar (e.g., AIRLOCK_1BIT -> TRIGGER_ONLY is
  forbidden for non-owners and under logic_only_lock), never clear blind mode, widen collar_group
  membership, or release logic_only_lock.
- Ulysses Pact (`logic_only_lock=True`): once armed, even the owner (`viewer is None`) is refused
  normal `send` to/from the locked panel, `blind: false`, and collar relaxation until a deterministic
  exit (`TERMINAL_CLEAN` / `CIRCUIT_POP`) fires or the owner invokes explicit `break_glass(reason=...)`.
- Owner Break-Glass (`break_glass`): owner-only (never in `barrier.AGENT_ROUTES`), releases
  `logic_only_lock`, permanently sets `tainted=True` (`blind_integrity_tainted=True`) for the panel
  and `run_id`, appends an immutable SHA-256 hash-chained `OWNER_BREAK_GLASS_OVERRIDE` record to
  Switchboard's Verified Ledger (`switchboard/ledger.py`), and logs a `collar_break_glass` hub event.
- No payload metadata leak on block: rejected egress raises `PermissionError` and logs only metadata
  (`from`, `to`, `endpoint`, `mode`, `byte_len`) in `collar_egress_blocked`, never message text.
"""
import json
import re
import threading

from . import barrier, ledger
from .store import new_id, now

SETTING_KEY = "panel_collars"
SETTING_TAINTED_RUNS = "panel_collar_tainted_runs"
SETTING_TAINTED_PANELS = "panel_collar_tainted_panels"
SETTING_GEN = "panel_collar_generation"
LEDGER_SCOPE = "collar"

MODES = ("OPEN", "BLIND_UI", "AIRLOCK_1BIT", "TRIGGER_ONLY")
MODE_RANK = {m: i for i, m in enumerate(MODES)}
SEALED_MODES = frozenset({"AIRLOCK_1BIT", "TRIGGER_ONLY"})
EXIT_KINDS = frozenset({"TERMINAL_CLEAN", "CIRCUIT_POP"})
MAX_TRIGGER_IDS = 16
TRIGGER_SPEC_KEYS = frozenset({"allowed_ids", "allowed_triggers", "require_sha256"})
CORRUPT_DENY_TRIGGER_SPEC = {"allowed_ids": [], "require_sha256": True, "_corrupt_denied": True}
COLLAR_SPEC_KEYS = frozenset({
    "mode", "group", "collar_group", "logic_only_lock", "run_id", "trigger_spec",
    "tainted", "blind_integrity_tainted",
})

# Use \A and \Z (never ^/$) so a trailing newline cannot smuggle extra bytes past regex validation.
AIRLOCK_1BIT_RX = re.compile(r"\ABIT:[01](?: SHA256:[0-9a-f]{64})?\Z")
TRIGGER_ONLY_RX = re.compile(r"\A(?:BIT:[01]|TRIGGER:([A-Za-z0-9_.-]{1,64}))( SHA256:[0-9a-f]{64})?\Z")
TERMINAL_RECEIPT_RX = re.compile(r"\ABIT:([01]) SHA256:([0-9a-f]{64})\Z")
SHA256_RX = re.compile(r"\A[0-9a-f]{64}\Z")
GROUP_RX = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")
TRIGGER_ID_RX = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z")
RUN_ID_RX = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")

LOCK_REFUSAL = "logic_only_lock active; wait for terminal_clean / circuit_pop or use explicit break_glass"
REDACTED_MARKER = "[BLINDED]"
UNRESOLVED_TARGET = "<unresolved>"

_COLLAR_LOCK = threading.RLock()


def _store(hub):
    return hub.s if hasattr(hub, "s") else hub


def generation(hub):
    """Return the monotonic collar/blind mutation generation counter (incremented under _COLLAR_LOCK)."""
    store = _store(hub)
    with _COLLAR_LOCK:
        val = store.setting(SETTING_GEN, 0)
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0


def _bump_generation(store):
    """Increment and persist the monotonic collar generation counter (caller holds _COLLAR_LOCK)."""
    val = store.setting(SETTING_GEN, 0)
    try:
        nxt = int(val or 0) + 1
    except (TypeError, ValueError):
        nxt = 1
    store.set_setting(SETTING_GEN, nxt)
    return nxt


def _all_collars(store):
    raw = store.setting(SETTING_KEY, {})
    return dict(raw) if isinstance(raw, dict) else {}


def _tainted_runs(store):
    raw = store.setting(SETTING_TAINTED_RUNS, {})
    return dict(raw) if isinstance(raw, dict) else {}


def _tainted_panels(store):
    raw = store.setting(SETTING_TAINTED_PANELS, {})
    return dict(raw) if isinstance(raw, dict) else {}


def _blind_set(store):
    raw = store.setting("blind_agents", [])
    return set(raw) if isinstance(raw, list) else set()


def _norm_mode(val):
    m = str(val or "OPEN").strip().upper()
    if m not in MODE_RANK:
        raise ValueError(f"unsupported collar mode {val!r}; expected one of {', '.join(MODES)}")
    return m


def _norm_group(val):
    if val is None or val == "":
        return None
    s = str(val).strip()
    if not s:
        return None
    if not GROUP_RX.match(s):
        raise ValueError(f"invalid collar group {val!r}; expected 1-64 chars of [A-Za-z0-9_.-]")
    return s


def _norm_run_id(val):
    if val is None or val == "":
        return None
    s = str(val).strip()
    if not s:
        return None
    if not RUN_ID_RX.match(s):
        raise ValueError(f"invalid run_id {val!r}; expected 1-128 chars of [A-Za-z0-9_.:-]")
    return s


def _norm_trigger_spec(val):
    """Validate strict allowlisted trigger_spec schema (`allowed_ids`, `require_sha256`); reject arbitrary keys/prose/nulls."""
    if val is None:
        return None
    if not isinstance(val, dict):
        raise ValueError("trigger_spec must be a JSON object or null")
    unknown = sorted(set(val) - TRIGGER_SPEC_KEYS)
    if unknown:
        raise ValueError(f"unsupported trigger_spec key(s): {', '.join(unknown)}; allowed: allowed_ids, require_sha256")
    out = {}
    has_ids = "allowed_ids" in val
    has_legacy = "allowed_triggers" in val
    if has_ids and val["allowed_ids"] is None:
        raise ValueError("trigger_spec.allowed_ids cannot be null; omit the key or pass a list")
    if has_legacy and val["allowed_triggers"] is None:
        raise ValueError("trigger_spec.allowed_triggers cannot be null; omit the key or pass a list")
    if has_ids and has_legacy and val["allowed_ids"] != val["allowed_triggers"]:
        raise ValueError("trigger_spec cannot specify conflicting allowed_ids and allowed_triggers")
    if has_ids or has_legacy:
        raw_list = val["allowed_ids"] if has_ids else val["allowed_triggers"]
        if not isinstance(raw_list, list):
            raise ValueError("trigger_spec.allowed_ids must be a list of trigger id strings")
        if len(raw_list) > MAX_TRIGGER_IDS:
            raise ValueError(f"trigger_spec.allowed_ids allows at most {MAX_TRIGGER_IDS} entries")
        clean = []
        seen = set()
        for item in raw_list:
            if not isinstance(item, str) or not TRIGGER_ID_RX.match(item):
                raise ValueError(
                    f"invalid trigger id {item!r}; expected 1-64 chars of [A-Za-z0-9_.-]"
                )
            if item not in seen:
                seen.add(item)
                clean.append(item)
        out["allowed_ids"] = clean
    if "require_sha256" in val:
        if val["require_sha256"] is None or not isinstance(val["require_sha256"], bool):
            raise ValueError("trigger_spec.require_sha256 must be a boolean (not null)")
        out["require_sha256"] = val["require_sha256"]
    return out


def _allowed_trigger_set(mode, spec):
    """Return frozenset of allowed trigger IDs for `(mode, spec)`, or None if unbounded."""
    if mode == "AIRLOCK_1BIT":
        return frozenset()
    if mode != "TRIGGER_ONLY":
        return None
    if isinstance(spec, dict):
        if spec.get("_corrupt_denied"):
            return frozenset()
        allowed = spec.get("allowed_ids")
        if allowed is None:
            allowed = spec.get("allowed_triggers")
        if allowed is not None:
            return frozenset(allowed)
    return None


def _requires_sha256(mode, spec):
    if mode not in SEALED_MODES:
        return False
    return bool(isinstance(spec, dict) and (spec.get("require_sha256") or spec.get("_corrupt_denied")))


def _is_monotonic_tightening(old_mode, old_spec, new_mode, new_spec):
    """True iff `(old_mode, old_spec) -> (new_mode, new_spec)` never broadens reads or egress wire grammar."""
    if old_mode != "OPEN" and new_mode == "OPEN":
        return False
    if old_mode in SEALED_MODES and new_mode not in SEALED_MODES:
        return False
    if old_mode not in SEALED_MODES:
        return True
    if old_mode == "AIRLOCK_1BIT" and new_mode == "TRIGGER_ONLY":
        return False
    if _requires_sha256(old_mode, old_spec) and not _requires_sha256(new_mode, new_spec):
        return False
    old_trigs = _allowed_trigger_set(old_mode, old_spec)
    new_trigs = _allowed_trigger_set(new_mode, new_spec)
    if old_trigs is not None:
        if new_trigs is None or not (new_trigs <= old_trigs):
            return False
    return True


def _default_record(blind=False):
    return {
        "mode": "BLIND_UI" if blind else "OPEN",
        "group": None,
        "logic_only_lock": False,
        "lock_id": None,
        "run_id": None,
        "panel_tainted": False,
        "run_tainted": False,
        "tainted": False,
        "trigger_spec": None,
    }


def get_collar(hub, aid):
    """Return normalized collar record for `aid` (merges legacy `blind_agents`, panel-level taint, and run-level taint)."""
    store = _store(hub)
    if not aid:
        rec = _default_record(False)
        rec["blind_integrity_tainted"] = False
        return rec
    with _COLLAR_LOCK:
        raw = _all_collars(store).get(aid)
        blind = aid in _blind_set(store)
        rec = _default_record(blind)
        if isinstance(raw, dict):
            rec.update(raw)
            try:
                rec["mode"] = _norm_mode(rec.get("mode") or "OPEN")
            except ValueError:
                # Fail closed if persisted mode is corrupt.
                rec["mode"] = "AIRLOCK_1BIT"
            if blind and rec["mode"] == "OPEN":
                rec["mode"] = "BLIND_UI"
            try:
                rec["group"] = _norm_group(rec.get("group")) if rec.get("group") else None
            except ValueError:
                rec["group"] = None
            rec["logic_only_lock"] = bool(rec.get("logic_only_lock"))
            rec["lock_id"] = rec.get("lock_id") if rec["logic_only_lock"] else None
            rec["run_id"] = rec.get("run_id") or None
            tspec = rec.get("trigger_spec")
            if tspec is not None:
                try:
                    rec["trigger_spec"] = _norm_trigger_spec(tspec)
                except ValueError:
                    # F06: fail CLOSED on invalid/corrupt persisted trigger_spec; reject all TRIGGER: messages.
                    rec["trigger_spec"] = dict(CORRUPT_DENY_TRIGGER_SPEC)
            else:
                rec["trigger_spec"] = None
        panel_tainted = (
            bool(rec.get("panel_tainted"))
            or (aid in _tainted_panels(store))
            or (rec.get("last_exit_kind") == "OWNER_BREAK_GLASS_OVERRIDE")
            or bool(rec.get("tainted_at"))
        )
        run_tainted = bool(rec["run_id"] and rec["run_id"] in _tainted_runs(store))
        rec["panel_tainted"] = panel_tainted
        rec["run_tainted"] = run_tainted
        rec["tainted"] = bool(panel_tainted or run_tainted or rec.get("tainted"))
        rec["blind_integrity_tainted"] = bool(rec["tainted"])
        return rec


def public_view(hub, aid):
    """Compact collar view exposed on `agent_view()`."""
    rec = get_collar(hub, aid)
    return {
        "mode": rec["mode"],
        "group": rec["group"],
        "logic_only_lock": rec["logic_only_lock"],
        "lock_id": rec["lock_id"],
        "run_id": rec["run_id"],
        "panel_tainted": rec["panel_tainted"],
        "run_tainted": rec["run_tainted"],
        "tainted": rec["tainted"],
        "blind_integrity_tainted": rec["tainted"],
        "trigger_spec": rec["trigger_spec"],
    }


def is_locked(hub, aid):
    """True when Ulysses Pact `logic_only_lock` is armed on `aid`."""
    return bool(aid and get_collar(hub, aid)["logic_only_lock"])


def has_any_active(hub):
    """True when any panel currently has legacy `blind`, a non-OPEN collar mode, or `logic_only_lock`."""
    store = _store(hub)
    with _COLLAR_LOCK:
        if _blind_set(store):
            return True
        for rec in _all_collars(store).values():
            if isinstance(rec, dict) and (
                rec.get("logic_only_lock") or str(rec.get("mode") or "OPEN").strip().upper() != "OPEN"
            ):
                return True
        return False


def check_lock_action(hub, aid, action="action"):
    """Refuse mutating/interactive actions (relaunch, terminal_input, etc.) while `logic_only_lock` is armed."""
    if not aid:
        return
    with _COLLAR_LOCK:
        col = get_collar(hub, aid)
        if col["logic_only_lock"]:
            _log_blocked(_store(hub), "owner", aid, f"lock:{action}", col["mode"], 0)
            raise PermissionError(LOCK_REFUSAL)


def same_sealed_group(hub, aid_a, aid_b):
    """True iff both agents belong to the same non-empty `collar_group` and both are in a sealed mode."""
    if not aid_a or not aid_b:
        return False
    with _COLLAR_LOCK:
        ca = get_collar(hub, aid_a)
        cb = get_collar(hub, aid_b)
        return bool(ca["group"] and ca["group"] == cb["group"]
                    and ca["mode"] in SEALED_MODES and cb["mode"] in SEALED_MODES)


def is_redacted(hub, aid, viewer=None, *, verified=True):
    """True when `aid`'s transcript/context must be hidden from `viewer`.

    Redacts whenever `aid` has `blind=True`, `mode != 'OPEN'`, or `logic_only_lock=True`, unless
    `verified` is True AND `viewer` is `aid` itself or a peer in the same sealed `collar_group`.
    Unverified HTTP header claims (`verified=False`) always fail closed to redacted.
    """
    if not aid:
        return False
    store = _store(hub)
    with _COLLAR_LOCK:
        col = get_collar(hub, aid)
        blind = aid in _blind_set(store)
        if not blind and col["mode"] == "OPEN" and not col["logic_only_lock"]:
            return False
        if verified and viewer and viewer not in ("owner", "system"):
            if viewer == aid:
                return False
            if same_sealed_group(hub, aid, viewer):
                return False
        return True


def _curtain_sets(store):
    """Build immutable `(setting_ver, locked_ids, redacted_ids)` under `_COLLAR_LOCK`."""
    with _COLLAR_LOCK:
        has_ver = hasattr(store, "_setting_ver")
        ver = store._setting_ver if has_ver else None
        cached = getattr(store, "_collar_curtain_cache", None) if has_ver else None
        if cached is not None and cached[0] == ver:
            return cached
        blind = _blind_set(store)
        all_c = _all_collars(store)
        locked = set()
        redacted = set(blind)
        for aid, raw in all_c.items():
            if not isinstance(raw, dict):
                continue
            try:
                mode = _norm_mode(raw.get("mode") or "OPEN")
            except ValueError:
                mode = "AIRLOCK_1BIT"
            is_lock = bool(raw.get("logic_only_lock"))
            if is_lock:
                locked.add(aid)
                redacted.add(aid)
            elif mode != "OPEN":
                redacted.add(aid)
        snap = (ver, frozenset(locked), frozenset(redacted))
        if has_ver:
            with store.lock:
                if not getattr(store.db, "in_transaction", False) and store._setting_ver == ver:
                    store._collar_curtain_cache = snap
        return snap


def curtain_reason_fast(hub, aid):
    """Return curtain block reason for unverified owner terminal stream/input, or None if OPEN.

    Uses the per-store version-stamped snapshot so uncollared keystrokes and output frames avoid
    SQLite queries and `_COLLAR_LOCK` contention while staying strictly linearizable with mutations.
    """
    if not aid:
        return None
    store = _store(hub)
    ver = getattr(store, "_setting_ver", None)
    cached = getattr(store, "_collar_curtain_cache", None)
    if cached is not None and ver is not None and cached[0] == ver:
        _, locked, redacted = cached
    else:
        _, locked, redacted = _curtain_sets(store)
    if aid in locked:
        return LOCK_REFUSAL
    if aid in redacted:
        return "agent is blinded/collared; terminal stream redacted"
    return None


def is_sterile_egress_text(text, mode="TRIGGER_ONLY", trigger_spec=None):
    """True iff `text` strictly conforms to the hub-validated wire grammar for `mode`."""
    if not isinstance(text, str) or not text:
        return False
    corrupt = isinstance(trigger_spec, dict) and bool(trigger_spec.get("_corrupt_denied"))
    req_sha = corrupt or bool(isinstance(trigger_spec, dict) and trigger_spec.get("require_sha256"))
    if mode == "AIRLOCK_1BIT":
        if not AIRLOCK_1BIT_RX.match(text):
            return False
        return (not req_sha) or (" SHA256:" in text)
    m = TRIGGER_ONLY_RX.match(text)
    if not m:
        return False
    trig_id, sha_part = m.group(1), m.group(2)
    if req_sha and not sha_part:
        return False
    if trig_id:
        if corrupt:
            return False
        if isinstance(trigger_spec, dict):
            allowed = trigger_spec.get("allowed_ids")
            if allowed is None:
                allowed = trigger_spec.get("allowed_triggers")
            if allowed is not None and trig_id not in allowed:
                return False
    return True


def _canonical_target(store, target):
    """Resolve `target` to a canonical stored agent/project ID, or literal '<unresolved>' (never caller prose)."""
    if target is None or target == "":
        return None
    if target in ("owner", "system"):
        return target
    try:
        ag = store.agent(target)
        if ag:
            return ag["id"]
        proj = store.project(target)
        if proj:
            return proj["id"]
    except Exception:
        pass
    return UNRESOLVED_TARGET


def _log_blocked(store, sender_id, to_target, endpoint, mode, byte_len):
    """Record a `collar_egress_blocked` hub event with canonical metadata only (never message text or caller `to`)."""
    canon_from = sender_id if sender_id in (None, "owner", "system") else _canonical_target(store, sender_id)
    canon_to = _canonical_target(store, to_target)
    meta = json.dumps({
        "from": canon_from,
        "to": canon_to,
        "endpoint": endpoint,
        "mode": mode,
        "byte_len": int(byte_len or 0),
    }, sort_keys=True, separators=(",", ":"))
    if canon_from and canon_from not in ("owner", "system", UNRESOLVED_TARGET):
        event_agent = canon_from
    elif canon_to and canon_to not in ("owner", "system", UNRESOLVED_TARGET):
        event_agent = canon_to
    else:
        event_agent = "owner"
    try:
        store.event(event_agent, "collar_egress_blocked", meta)
    except Exception:
        pass


def check_egress(hub, sender_id, endpoint, *, to_target=None, byte_len=0):
    """Hard-reject non-send egress (`note`, `ask`, `notify`, `reply`, etc.) for sealed/locked panels."""
    if not sender_id or sender_id in ("owner", "system"):
        return
    store = _store(hub)
    with _COLLAR_LOCK:
        col = get_collar(hub, sender_id)
        if col["mode"] in SEALED_MODES or col["logic_only_lock"]:
            _log_blocked(store, sender_id, to_target, endpoint, col["mode"], byte_len)
            if col["logic_only_lock"] and col["mode"] not in SEALED_MODES:
                raise PermissionError(LOCK_REFUSAL)
            raise PermissionError(
                f"collar ({col['mode']}) blocked egress on {endpoint} (byte_len={int(byte_len or 0)})"
            )


def check_inbound(hub, sender_id, to_id, *, is_owner=False, text="", attachments=None):
    """Enforce recipient `logic_only_lock` and sealed-mode inbound isolation.

    Returns True iff admission relied strictly on the recipient's sterile-only cross-boundary
    trigger path (`TRIGGER_ONLY`), so callers preserve sterile classification through enqueue,
    claim, and rendering (F08-F09a); otherwise returns False.
    """
    if not to_id:
        return False
    store = _store(hub)
    with _COLLAR_LOCK:
        tcol = get_collar(hub, to_id)
        byte_len = len((text or "").encode("utf-8"))
        in_group = (not is_owner and sender_id not in (None, "owner", "system")
                    and same_sealed_group(hub, sender_id, to_id))
        if tcol["logic_only_lock"] and not in_group:
            _log_blocked(store, sender_id or ("owner" if is_owner else "system"), to_id, "send", tcol["mode"], byte_len)
            raise PermissionError(LOCK_REFUSAL)
        if tcol["mode"] in SEALED_MODES and not in_group and not is_owner and sender_id != "system":
            if tcol["mode"] == "TRIGGER_ONLY" and not attachments and is_sterile_egress_text(
                text, "TRIGGER_ONLY", tcol.get("trigger_spec")
            ):
                return True
            _log_blocked(store, sender_id, to_id, "send", tcol["mode"], byte_len)
            raise PermissionError(
                f"collar ({tcol['mode']}) blocked inbound send from outside collar_group (byte_len={byte_len})"
            )
        return False


def check_send(hub, sender_id, to_id, text, attachments=None, *, is_owner=False):
    """Validate `Hub.send` against sender egress collar and recipient lock/inbound rules.

    Returns `{ok, sterile_egress, sterile_inbound, same_group, sender_mode, target_mode}`.
    When `sterile_egress` is True (either sender-required or recipient-required sterile boundary),
    callers must NOT append `claims.FOOTER` or prose wrappers.
    """
    store = _store(hub)
    raw = "" if text is None else str(text)
    byte_len = len(raw.encode("utf-8"))
    atts = list(attachments or ())
    sterile_egress = False
    in_group = False
    sender_mode = "OPEN"

    with _COLLAR_LOCK:
        if not is_owner and sender_id and sender_id not in ("owner", "system"):
            scol = get_collar(hub, sender_id)
            sender_mode = scol["mode"]
            in_group = same_sealed_group(hub, sender_id, to_id)
            if scol["mode"] in SEALED_MODES:
                if not in_group:
                    if atts:
                        _log_blocked(store, sender_id, to_id, "send", scol["mode"], byte_len)
                        raise PermissionError(
                            f"collar ({scol['mode']}) blocked cross-boundary attachments on send"
                        )
                    if not is_sterile_egress_text(raw, scol["mode"], scol.get("trigger_spec")):
                        _log_blocked(store, sender_id, to_id, "send", scol["mode"], byte_len)
                        raise PermissionError(
                            f"collar ({scol['mode']}) blocked non-sterile send outside collar_group (byte_len={byte_len})"
                        )
                    sterile_egress = True
            elif scol["logic_only_lock"]:
                if not in_group:
                    if atts or not is_sterile_egress_text(raw, "TRIGGER_ONLY", scol.get("trigger_spec")):
                        _log_blocked(store, sender_id, to_id, "send", scol["mode"], byte_len)
                        raise PermissionError(LOCK_REFUSAL)
                    sterile_egress = True

        target_mode = get_collar(hub, to_id)["mode"] if to_id else "OPEN"
        sterile_inbound = bool(check_inbound(hub, sender_id, to_id, is_owner=is_owner, text=raw, attachments=atts))
        sterile_egress = bool(sterile_egress or sterile_inbound)
        return {
            "ok": True,
            "sterile_egress": sterile_egress,
            "sterile_inbound": sterile_inbound,
            "same_group": in_group,
            "sender_mode": sender_mode,
            "target_mode": target_mode,
        }


def _sync_blind_setting(store, aid, on):
    cur = _blind_set(store)
    if on:
        cur.add(aid)
    else:
        cur.discard(aid)
    store.set_setting("blind_agents", sorted(cur))


def _group_members(store, group_name, exclude_aid=None):
    out = []
    for aid, rec in _all_collars(store).items():
        if aid == exclude_aid or not isinstance(rec, dict):
            continue
        if rec.get("group") == group_name:
            out.append((aid, rec))
    return out


def set_collar(hub, aid, spec, *, viewer=None):
    """Update collar state for `aid` enforcing strict monotonic agent tightening and `logic_only_lock`."""
    if not isinstance(spec, dict):
        raise ValueError("collar must be a JSON object")
    unknown_keys = sorted(set(spec) - COLLAR_SPEC_KEYS)
    if unknown_keys:
        raise ValueError(f"unsupported collar key(s): {', '.join(unknown_keys)}")
    store = _store(hub)
    ag = store.agent(aid)
    if not ag:
        raise LookupError(aid)

    is_owner = viewer is None or viewer == "owner"
    if not is_owner:
        me = store.agent(viewer)
        if not me or me.get("gone"):
            raise PermissionError("unknown or removed agent")
        if not barrier.unlimited(me["project"]) and me["project"] != ag["project"]:
            raise PermissionError("agents may only tighten collars on their own project")

    with _COLLAR_LOCK:
        cur = get_collar(hub, aid)
        new_mode = _norm_mode(spec["mode"]) if "mode" in spec else cur["mode"]
        group_key = "group" if "group" in spec else ("collar_group" if "collar_group" in spec else None)
        new_group = _norm_group(spec[group_key]) if group_key is not None else cur["group"]
        new_lock = bool(spec["logic_only_lock"]) if "logic_only_lock" in spec else cur["logic_only_lock"]
        new_run_id = _norm_run_id(spec["run_id"]) if "run_id" in spec else cur["run_id"]
        new_trigger_spec = _norm_trigger_spec(spec["trigger_spec"]) if "trigger_spec" in spec else cur["trigger_spec"]

        # Nobody may manually clear `tainted`.
        if "tainted" in spec and not spec["tainted"] and cur["tainted"]:
            raise PermissionError("tainted (blind_integrity_tainted) cannot be cleared manually")
        if "blind_integrity_tainted" in spec and not spec["blind_integrity_tainted"] and cur["tainted"]:
            raise PermissionError("blind_integrity_tainted cannot be cleared manually")

        # Ulysses Pact: under logic_only_lock, even the owner cannot relax, broaden wire grammar, clear lock, or change group/spec.
        if cur["logic_only_lock"]:
            if (not new_lock
                    or not _is_monotonic_tightening(cur["mode"], cur["trigger_spec"], new_mode, new_trigger_spec)
                    or new_group != cur["group"]
                    or new_run_id != cur["run_id"]
                    or new_trigger_spec != cur["trigger_spec"]):
                raise PermissionError(LOCK_REFUSAL)

        # Nobody may admit a panel into a collar_group that currently has an active logic_only_lock member
        # (including promoting a panel already carrying the group label into sealed membership).
        if new_group and (
            new_group != cur["group"] or (cur["mode"] not in SEALED_MODES and new_mode in SEALED_MODES)
        ):
            members = _group_members(store, new_group, exclude_aid=aid)
            if any(bool(r.get("logic_only_lock")) for _, r in members):
                raise PermissionError(LOCK_REFUSAL)

        # Strict monotonic tightening + D01/D06/F05 policies for agents (including maintainer agents):
        if not is_owner:
            vcol = get_collar(hub, viewer)
            viewer_sealed = (vcol["mode"] in SEALED_MODES) or bool(vcol["logic_only_lock"])
            if viewer_sealed:
                # D06: sealed/locked agents cannot mutate another panel's collar OR any public collar metadata
                # (group, run_id, trigger_spec) on themselves.
                if aid != viewer or any(k in spec for k in ("group", "collar_group", "run_id", "trigger_spec")):
                    check_egress(
                        hub, viewer, "collar", to_target=aid,
                        byte_len=len(json.dumps(spec, default=str).encode("utf-8")),
                    )
            if not _is_monotonic_tightening(cur["mode"], cur["trigger_spec"], new_mode, new_trigger_spec):
                raise PermissionError("agents may only tighten collar mode/grammar, never broaden or downgrade")
            if cur["logic_only_lock"] and not new_lock:
                raise PermissionError(LOCK_REFUSAL)
            # D06: once a panel is sealed, caller-controlled public collar metadata is strictly owner-only.
            if cur["mode"] in SEALED_MODES:
                if new_group != cur["group"]:
                    raise PermissionError("agents may not change collar_group once sealed")
                if new_run_id != cur["run_id"]:
                    raise PermissionError("agents may not modify run_id once sealed; owner-only")
                if new_trigger_spec != cur["trigger_spec"]:
                    raise PermissionError("agents may not modify trigger_spec once sealed; owner-only")
            if new_group:
                members = _group_members(store, new_group, exclude_aid=aid)
                has_sealed = any(
                    str(r.get("mode") or "OPEN").strip().upper() in SEALED_MODES
                    for _, r in members
                )
                if new_group != cur["group"]:
                    if cur["mode"] != "OPEN":
                        raise PermissionError("agents may not change collar_group once collared")
                    if members:
                        if aid == viewer:
                            raise PermissionError("agent may not join an existing collar_group")
                        # D01: admission into an occupied sealed group is strictly owner-only (even for existing members).
                        if has_sealed:
                            raise PermissionError(
                                "only the owner may admit a panel into an occupied sealed collar_group"
                            )
                elif cur["mode"] not in SEALED_MODES and new_mode in SEALED_MODES and has_sealed:
                    # D01: promoting an unsealed panel carrying the group label into an occupied sealed group is owner-only.
                    raise PermissionError(
                        "only the owner may admit a panel into an occupied sealed collar_group"
                    )
            elif cur["group"] is not None and cur["mode"] != "OPEN":
                raise PermissionError("agents may not change collar_group once collared")

        if new_lock:
            lock_id = cur["lock_id"] or new_id("lock")
        else:
            lock_id = None

        # D02: panel-level taint persists permanently independent of run_id; combine panel + run provenance.
        panel_tainted = bool(cur.get("panel_tainted")) or (aid in _tainted_panels(store))
        run_tainted = bool(new_run_id and new_run_id in _tainted_runs(store))
        tainted = bool(panel_tainted or run_tainted)

        updated = {
            **cur,
            "mode": new_mode,
            "group": new_group,
            "logic_only_lock": new_lock,
            "lock_id": lock_id,
            "run_id": new_run_id,
            "panel_tainted": panel_tainted,
            "run_tainted": run_tainted,
            "tainted": tainted,
            "trigger_spec": new_trigger_spec,
            "updated_at": now(),
        }
        updated.pop("blind_integrity_tainted", None)

        all_c = _all_collars(store)
        all_c[aid] = updated
        with store.tx():
            store.set_setting(SETTING_KEY, all_c)
            if new_mode != "OPEN" or new_lock:
                _sync_blind_setting(store, aid, True)
            elif is_owner and new_mode == "OPEN" and not new_lock:
                _sync_blind_setting(store, aid, False)
            _bump_generation(store)
            store.event(
                aid,
                "collar_updated",
                json.dumps({
                    "mode": new_mode,
                    "group": new_group,
                    "logic_only_lock": new_lock,
                    "lock_id": lock_id,
                    "run_id": new_run_id,
                    "tainted": tainted,
                    "by": viewer or "owner",
                }, sort_keys=True, separators=(",", ":")),
            )
        return public_view(hub, aid)


def set_blind(hub, aid, on, *, viewer=None):
    """Sync legacy `blind: true/false` toggle with collar invariants (`logic_only_lock` + monotonic agent rule)."""
    store = _store(hub)
    want = bool(on)
    is_owner = viewer is None or viewer == "owner"
    if not is_owner:
        me = store.agent(viewer)
        ag = store.agent(aid)
        if not me or me.get("gone"):
            raise PermissionError("unknown or removed agent")
        if not barrier.unlimited(me["project"]) and (not ag or ag["project"] != me["project"]):
            raise PermissionError("agents may only change blind mode on their own project")
        if not want:
            raise PermissionError("only the owner may unmask a blinded tab")

    with _COLLAR_LOCK:
        cur = get_collar(hub, aid)
        with store.tx():
            if not want:
                if cur["logic_only_lock"]:
                    raise PermissionError(LOCK_REFUSAL)
                if cur["mode"] in SEALED_MODES:
                    raise PermissionError(f"cannot unmask while collar mode is {cur['mode']}; relax collar to OPEN first")
                _sync_blind_setting(store, aid, False)
                if cur["mode"] == "BLIND_UI":
                    all_c = _all_collars(store)
                    rec = dict(all_c.get(aid) or cur)
                    rec.pop("blind_integrity_tainted", None)
                    rec["mode"] = "OPEN"
                    rec["updated_at"] = now()
                    all_c[aid] = rec
                    store.set_setting(SETTING_KEY, all_c)
            else:
                _sync_blind_setting(store, aid, True)
                if cur["mode"] == "OPEN":
                    all_c = _all_collars(store)
                    rec = dict(all_c.get(aid) or cur)
                    rec.pop("blind_integrity_tainted", None)
                    rec["mode"] = "BLIND_UI"
                    rec["updated_at"] = now()
                    all_c[aid] = rec
                    store.set_setting(SETTING_KEY, all_c)
            _bump_generation(store)
            store.event(aid, "system", f"blind curtain {'enabled' if want else 'disabled'}")
        return want


def release_lock(hub, aid, *, exit_kind="TERMINAL_CLEAN", receipt_sha256=None, terminal_receipt=None, reason=""):
    """Deterministically release `logic_only_lock` on `TERMINAL_CLEAN` or `CIRCUIT_POP` without tainting."""
    store = _store(hub)
    if not store.agent(aid):
        raise LookupError(aid)

    kind = str(exit_kind or "").strip().upper()
    if kind not in EXIT_KINDS:
        raise ValueError(f"unsupported exit_kind {exit_kind!r}; expected TERMINAL_CLEAN or CIRCUIT_POP")

    if terminal_receipt is not None:
        m = TERMINAL_RECEIPT_RX.match(str(terminal_receipt))
        if not m:
            raise ValueError("terminal_receipt must match exact 'BIT:[01] SHA256:<64hex>'")
        extracted = m.group(2)
        if receipt_sha256 is not None and str(receipt_sha256).strip().lower() != extracted:
            raise ValueError("receipt_sha256 does not match terminal_receipt")
        receipt_sha256 = extracted

    clean_sha = None
    if receipt_sha256 is not None and str(receipt_sha256).strip() != "":
        cand = str(receipt_sha256).strip()
        if not SHA256_RX.match(cand):
            raise ValueError("receipt_sha256 must be 64 lowercase hex characters")
        clean_sha = cand

    clean_reason = (reason or "").strip()[:300]
    if kind == "TERMINAL_CLEAN" and not clean_sha:
        raise ValueError("TERMINAL_CLEAN requires a 64-hex receipt_sha256 or valid terminal_receipt")
    if kind == "CIRCUIT_POP" and not clean_reason:
        raise ValueError("CIRCUIT_POP requires a deterministic breaker reason")

    with _COLLAR_LOCK:
        cur = get_collar(hub, aid)
        was_locked = bool(cur["logic_only_lock"])
        prev_lock_id = cur["lock_id"]
        tainted = bool(cur["tainted"])
        ts = now()

        updated = {
            **cur,
            "logic_only_lock": False,
            "lock_id": None,
            "last_lock_id": prev_lock_id,
            "tainted": tainted,
            "last_exit_kind": kind,
            "last_exit_reason": clean_reason,
            "last_exit_receipt_sha256": clean_sha,
            "released_at": ts,
            "updated_at": ts,
        }
        updated.pop("blind_integrity_tainted", None)
        all_c = _all_collars(store)
        all_c[aid] = updated
        with store.tx():
            store.set_setting(SETTING_KEY, all_c)
            _bump_generation(store)
            store.event(
                aid,
                "collar_lock_released",
                json.dumps({
                    "agent_id": aid,
                    "exit_kind": kind,
                    "lock_id": prev_lock_id,
                    "run_id": cur["run_id"],
                    "receipt_sha256": clean_sha,
                    "reason": clean_reason,
                    "tainted": tainted,
                }, sort_keys=True, separators=(",", ":")),
            )
        return {
            "ok": True,
            "agent_id": aid,
            "released": was_locked,
            "exit_kind": kind,
            "lock_id": prev_lock_id,
            "run_id": cur["run_id"],
            "receipt_sha256": clean_sha,
            "reason": clean_reason,
            "tainted": tainted,
            "blind_integrity_tainted": tainted,
            "collar": public_view(hub, aid),
        }


def break_glass(hub, aid, reason="", *, actor="owner", ledger_scope=LEDGER_SCOPE):
    """Owner-only emergency takeback: releases `logic_only_lock`, permanently taints panel/run, and writes
    an immutable SHA-256 hash-chained `OWNER_BREAK_GLASS_OVERRIDE` record to Switchboard's Verified Ledger."""
    store = _store(hub)
    ag = store.agent(aid)
    if not ag:
        raise LookupError(aid)
    clean_reason = (reason or "").strip()[:500]
    if not clean_reason:
        raise ValueError("reason is required for break_glass")

    with _COLLAR_LOCK:
        # V6-S2-09: refuse to join an active outer SQLite transaction so the release+taint commit ALWAYS
        # persists durably to disk BEFORE the verified override record is appended to the immutable ledger.
        with store.lock:
            if getattr(store.db, "in_transaction", False):
                raise RuntimeError("break_glass must not run inside an active outer transaction")
        cur = get_collar(hub, aid)
        was_locked = bool(cur["logic_only_lock"])
        prev_lock_id = cur["lock_id"]
        run_id = cur["run_id"]
        ts = now()

        # V6-S2-09: commit the SQLite release + taint transaction FIRST so a failed DB commit can NEVER
        # leave behind a verified override record in the immutable ledger for an uncommitted state change.
        tp = _tainted_panels(store)
        tp[aid] = {
            "utc": ts,
            "lock_id": prev_lock_id,
            "run_id": run_id,
            "reason": clean_reason,
            "ledger_scope": ledger_scope,
            "ledger_entry_id": None,
            "entry_hash": None,
        }
        tr = None
        if run_id:
            tr = _tainted_runs(store)
            tr[run_id] = {
                "utc": ts,
                "lock_id": prev_lock_id,
                "agent_id": aid,
                "reason": clean_reason,
                "ledger_scope": ledger_scope,
                "ledger_entry_id": None,
                "entry_hash": None,
            }

        updated = {
            **cur,
            "logic_only_lock": False,
            "lock_id": None,
            "last_lock_id": prev_lock_id,
            "panel_tainted": True,
            "run_tainted": bool(run_id),
            "tainted": True,
            "tainted_at": ts,
            "tainted_reason": clean_reason,
            "last_exit_kind": "OWNER_BREAK_GLASS_OVERRIDE",
            "last_ledger_entry_id": None,
            "last_ledger_entry_hash": None,
            "updated_at": ts,
        }
        updated.pop("blind_integrity_tainted", None)
        all_c = _all_collars(store)
        all_c[aid] = updated
        with store.tx():
            store.set_setting(SETTING_TAINTED_PANELS, tp)
            if tr is not None:
                store.set_setting(SETTING_TAINTED_RUNS, tr)
            store.set_setting(SETTING_KEY, all_c)
            _bump_generation(store)

        entry = ledger.append_entry(
            ledger_scope,
            "verdict",
            f"OWNER_BREAK_GLASS_OVERRIDE:{aid}:{prev_lock_id or 'unlocked'}",
            {
                "event": "OWNER_BREAK_GLASS_OVERRIDE",
                "utc": ts,
                "lock_id": prev_lock_id,
                "agent_id": aid,
                "project": ag.get("project"),
                "run_id": run_id,
                "was_locked": was_locked,
                "reason": clean_reason,
                "blind_integrity_tainted": True,
                "ok": False,
                "summary": (f"OWNER_BREAK_GLASS_OVERRIDE agent={aid} lock_id={prev_lock_id} "
                            f"run_id={run_id}: {clean_reason[:200]}"),
            },
            label=f"OWNER_BREAK_GLASS_OVERRIDE {aid} ({prev_lock_id or 'unlocked'})",
            actor=actor or "owner",
            verification="verified",
            item_id=prev_lock_id or aid,
            item_type="OWNER_BREAK_GLASS_OVERRIDE",
            channel="collar",
        )

        tp[aid]["ledger_entry_id"] = entry["id"]
        tp[aid]["entry_hash"] = entry["entry_hash"]
        if tr is not None:
            tr[run_id]["ledger_entry_id"] = entry["id"]
            tr[run_id]["entry_hash"] = entry["entry_hash"]
        updated["last_ledger_entry_id"] = entry["id"]
        updated["last_ledger_entry_hash"] = entry["entry_hash"]
        all_c[aid] = updated
        with store.tx():
            store.set_setting(SETTING_TAINTED_PANELS, tp)
            if tr is not None:
                store.set_setting(SETTING_TAINTED_RUNS, tr)
            store.set_setting(SETTING_KEY, all_c)
            store.event(
                aid,
                "collar_break_glass",
                json.dumps({
                    "event": "OWNER_BREAK_GLASS_OVERRIDE",
                    "agent_id": aid,
                    "lock_id": prev_lock_id,
                    "run_id": run_id,
                    "was_locked": was_locked,
                    "reason": clean_reason,
                    "ledger_scope": ledger_scope,
                    "ledger_entry_id": entry["id"],
                    "entry_hash": entry["entry_hash"],
                    "blind_integrity_tainted": True,
                }, sort_keys=True, separators=(",", ":")),
            )
        chain = ledger.verify_chain(ledger_scope)
        return {
            "ok": True,
            "event": "OWNER_BREAK_GLASS_OVERRIDE",
            "agent_id": aid,
            "was_locked": was_locked,
            "lock_id": prev_lock_id,
            "run_id": run_id,
            "reason": clean_reason,
            "tainted": True,
            "blind_integrity_tainted": True,
            "collar": public_view(hub, aid),
            "ledger_scope": ledger_scope,
            "ledger_entry": entry,
            "chain": chain,
        }
