"""Mandatory stack-wide Axiom 0 + Axiomatics + Axiom Host gate and certificate registry for ALL coprocessors (no exceptions)."""

import hashlib
import json
import math
import os
import re
import secrets
import threading

from .store import now

_LOCK = threading.RLock()

POLICY_VERSION = "axiom0-coprocessor-v1"

COPROCESSOR_CLASSES = (
    "off_gpu_cartographer",
    "collapsed_headless_tool",
    "verified_ledger_memory",
    "bolt_molt",
    "omni_ux_contract",
    "general_coprocessor",
)

# Coprocessor target identification across the stack (zero false positives on standard training/benchmark runs)
_COPROCESSOR_TARGET_RX = re.compile(
    r"(?:"
    r"\bcoprocessor(?:s)?\b"
    r"|\boff[\s_-]?gpu[\s_-]?cartographer\b"
    r"|\bstructural[\s_-]?cartographer\b"
    r"|\bcollapsed[\s_-]?headless(?:[\s_-]?tool)?\b"
    r"|\bheadless[\s_-]?tool[\s_-]?coproc\w*\b"
    r"|\b(?:blender|cad|meshmixer|creative)[\s_-]?coproc\w*\b"
    r"|\b(?:bolt|molt)[\s_-]?coproc\w*\b"
    r"|\bshed[\s_-]?shell[\s_-]?coproc\w*\b"
    r"|\bstructural[\s_-]?drafter\b"
    r"|\b(?:omni|ux|zero[\s_-]?chrome|verified[\s_-]?ledger|vl)[\s_-]?coproc\w*\b"
    r"|\bcoprocessor[\s_-]?contract\b"
    r")",
    re.I,
)

# Explicit Axiom 0 / Axiomatics / Toggle-OFF bypass attempts are ALWAYS hard-blocked (even on test commands)
_AXIOM_BYPASS_RX = re.compile(
    r"(?:"
    r"--(?:no|skip|bypass|disable)[-_]axiom(?:0|s|atics)?\b"
    r"|--(?:skip|bypass|disable)[-_]toggle[-_]?off(?:[-_]?parity)?\b"
    r"|\b(?:AXIOM0_SKIP|SKIP_AXIOM0|BYPASS_AXIOM0|DISABLE_AXIOM0|UNVERIFIED_COPROCESSOR)\s*=\s*(?:1|true|yes|on)\b"
    r"|\b(?:skip|no|bypass|without)[\s_-]axiom0\b"
    r"|\bunverified[\s_-]coprocessor\b"
    r")",
    re.I,
)

# Activation / serving / blast-radius widening / production / ship verbs on a coprocessor target
_ACTIVATION_OR_SHIP_RX = re.compile(
    r"(?:"
    r"\b(?:activate|activation|enable|deploy|ship|serve|rollout|promote|widen|live|production)\b"
    r"|--(?:enable|activate)[-_]coprocessor\b"
    r"|--coprocessor[-_](?:on|enable|live|activate)\b"
    r"|\bCOPROCESSOR_(?:ENABLE|LIVE|ACTIVE)\s*=\s*(?:1|true|yes|on)\b"
    r"|\bgit\s+(?:-C\s+\S+\s+)?push\b"
    r"|\bhf\s+upload\b|\bhuggingface-cli\s+upload\b"
    r"|\bgh\s+(?:pr\s+create|release\s+create)\b"
    r"|\bpublish\b"
    r")",
    re.I,
)

# External push/publish commands that can NEVER be exempted as offline dry-runs
_SHIP_PUSH_RX = re.compile(
    r"(?:\bgit\s+(?:-C\s+\S+\s+)?push\b|\bhf\s+upload\b|\bhuggingface-cli\s+upload\b|"
    r"\bgh\s+(?:pr\s+create|release\s+create)\b|\bpublish\b|\bship\b|\bdeploy\b|\brollout\b)",
    re.I,
)

# Offline research / verification / falsifier / dry-run markers (allowed so teams can build & verify Axiom 0 proofs)
_OFFLINE_VERIFY_RX = re.compile(
    r"(?:"
    r"\b(?:pytest|unittest|falsify|falsifier|verify[-_]?axiom|axiom[-_]?check|dry[-_]?run)\b"
    r"|--(?:dry-run|toggle-off|check-only|verify-only)\b"
    r"|(?:^|[\\/\s])test_[A-Za-z0-9_.-]+\.py\b"
    r")",
    re.I,
)

# Forbidden proof placeholder tokens inside formal verification payloads
_PROOF_PLACEHOLDER_RX = re.compile(
    r"(?:\bsorryAx\b|\bTODO_PROOF\b|\bMOCK_AXIOM\b|\bUNVERIFIED_PLACEHOLDER\b|\bPLACEHOLDER_AXIOM\b)",
    re.I,
)

_ID_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS coprocessor_axiom_certs (
    id                    TEXT PRIMARY KEY,
    project               TEXT NOT NULL,
    coprocessor_id        TEXT NOT NULL,
    coprocessor_class     TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'verified',
    proof_path            TEXT NOT NULL,
    proof_sha256          TEXT NOT NULL,
    spec_path             TEXT DEFAULT '',
    spec_sha256           TEXT DEFAULT '',
    attest_id             TEXT NOT NULL,
    job_id                TEXT DEFAULT '',
    axiom0_blast_radius   TEXT NOT NULL,
    axioms_json           TEXT NOT NULL DEFAULT '[]',
    falsifiers_json       TEXT NOT NULL DEFAULT '[]',
    toggle_off_diff       REAL DEFAULT 0.0,
    artifact_sha256s_json TEXT NOT NULL DEFAULT '{}',
    note                  TEXT DEFAULT '',
    actor                 TEXT DEFAULT 'owner',
    created_at            TEXT NOT NULL,
    revoked_at            TEXT DEFAULT '',
    revoke_reason         TEXT DEFAULT '',
    revoked_by            TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS coproc_axiom_proj_id_idx
    ON coprocessor_axiom_certs(project, coprocessor_id, status);
CREATE INDEX IF NOT EXISTS coproc_axiom_proj_status_idx
    ON coprocessor_axiom_certs(project, status, created_at);
"""


def ensure_schema(store):
    """Idempotently create the Host coprocessor Axiom 0 certificate registry table."""
    with _LOCK:
        store.db.executescript(SCHEMA)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _json_loads(s, default):
    if not s:
        return default
    try:
        v = json.loads(s)
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


def _norm_id(raw, label="coprocessor_id"):
    v = (raw or "").strip()
    if not v or not _ID_RX.match(v):
        raise ValueError(f"{label} must match [A-Za-z0-9][A-Za-z0-9_.:-]{{0,95}} (got {raw!r})")
    return v


def _norm_class(raw):
    c = (raw or "general_coprocessor").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "cartographer": "off_gpu_cartographer",
        "structural_cartographer": "off_gpu_cartographer",
        "blender": "collapsed_headless_tool",
        "cad": "collapsed_headless_tool",
        "headless": "collapsed_headless_tool",
        "headless_tool": "collapsed_headless_tool",
        "creative": "collapsed_headless_tool",
        "ledger": "verified_ledger_memory",
        "memory": "verified_ledger_memory",
        "vl": "verified_ledger_memory",
        "bolt": "bolt_molt",
        "molt": "bolt_molt",
        "omni": "omni_ux_contract",
        "ux": "omni_ux_contract",
        "zerochrome": "omni_ux_contract",
        "general": "general_coprocessor",
        "coprocessor": "general_coprocessor",
    }
    c = aliases.get(c, c)
    if c not in COPROCESSOR_CLASSES:
        raise ValueError(f"coprocessor_class must be one of {COPROCESSOR_CLASSES} (got {raw!r})")
    return c


def proof_schema():
    """Return the canonical JSON proof schema required for Host Axiom 0 + Axiomatics + Axiom verification."""
    return {
        "policy": POLICY_VERSION,
        "enforced": "MANDATORY_STACK_WIDE_NO_EXCEPTIONS",
        "directive": "Direct Owner Hard Invariant (2026-12-28 10:36-10:37 PST): Axiom 0 + Axiomatics + Axiom required for ALL coprocessors, zero exceptions.",
        "classes": list(COPROCESSOR_CLASSES),
        "required_proof_json": {
            "kind": "coprocessor_axiom_proof_v1",
            "coprocessor_id": "string (e.g. off-gpu-cartographer-v1)",
            "coprocessor_class": "one of classes above",
            "axiom0": {
                "verified": True,
                "fail_closed": True,
                "soft_override": False,
                "irreversible_ruin_blocked": True,
                "blast_radius_bound": "explicit bounded scope proof (e.g. read-only CPU sandbox, zero prod write authority, two-key write-once gate)",
            },
            "axiomatics": {
                "grounded": True,
                "axioms": [
                    {"id": "A0", "statement": "Axiom 0: asymmetry of irreversible ruin — fail-closed boundary, zero unmodeled blast radius"},
                    {"id": "A1", "statement": "explicit formal coprocessor invariant"},
                ],
                "spec_path": "optional local path to formal spec/proof file (Host checks SHA-256 if given)",
                "spec_sha256": "optional sha256 hex of spec_path",
            },
            "axiom": {
                "verified": True,
                "verifier": "verifier name / theorem checker / deterministic harness",
                "violations": 0,
                "sorry_count": 0,
                "failed_axioms": [],
            },
            "no_side_falsifiers": [
                {"id": "NF-1", "description": "deterministic NO-side falsifier", "deterministic": True, "passed": True}
            ],
            "toggle_off_parity": {
                "ok": True,
                "default_off": True,
                "toggle_off_diff": 0.0,
            },
            "attest_id": "att-... (Hub-verified passing sb attest receipt, ok=1)",
            "job_id": "optional job-... (Hub-verified finished exit_code=0 job)",
            "artifact_sha256s": {"optional/local/artifact/path": "sha256_hex"},
        },
        "cli_examples": [
            "sb axiom schema",
            "sb axiom check --proof path/to/axiom_proof.json --attest att-...",
            "sb axiom verify off-gpu-cartographer-v1 --class off_gpu_cartographer --proof path/to/axiom_proof.json --attest att-... --job job-...",
            "sb axiom status",
        ],
    }


def is_coprocessor_target(*, name="", division="", argv=(), receipt_obj=None, coprocessor_id="", tags=(), extra_texts=()):
    """Return True if the target identifies a coprocessor subject to mandatory Axiom 0 + Axiomatics + Axiom gating."""
    if (coprocessor_id or "").strip():
        return True
    if isinstance(receipt_obj, dict):
        if receipt_obj.get("coprocessor") is True:
            return True
        if (receipt_obj.get("coprocessor_id") or "").strip() or (receipt_obj.get("coprocessor_class") or "").strip():
            return True
        kind = str(receipt_obj.get("kind") or receipt_obj.get("artifact_kind") or "").lower()
        if "coprocessor" in kind:
            return True
    hay_parts = [str(name or ""), str(division or ""), " ".join(str(a) for a in (argv or ()))]
    hay_parts.extend(str(t) for t in (tags or ()))
    hay_parts.extend(str(t) for t in (extra_texts or ()))
    raw = " ".join(hay_parts)
    norm = re.sub(r"[_-]+", " ", raw)
    return bool(_COPROCESSOR_TARGET_RX.search(raw) or _COPROCESSOR_TARGET_RX.search(norm))


def _check_bypass_attempt(name="", argv=(), env=None):
    parts = [str(name or ""), " ".join(str(a) for a in (argv or ()))]
    if isinstance(env, dict):
        for k, v in env.items():
            parts.append(f"{k}={v}")
    raw = " ".join(parts)
    m = _AXIOM_BYPASS_RX.search(raw) or _AXIOM_BYPASS_RX.search(re.sub(r"[_]+", " ", raw))
    return m.group(0) if m else ""


def validate_proof(store, project, *, proof_path="", proof_obj=None, attest_id="", job_id="", require_attest=True):
    """Fail-closed Host verification of all 6 Axiom 0 + Axiomatics + Axiom gates for a coprocessor proof bundle."""
    ensure_schema(store)
    rp = (proof_path or "").strip()
    raw_text = ""
    proof_sha = ""
    reasons = []
    checks = []

    if proof_obj is None:
        if not rp:
            return {
                "ok": False, "policy": POLICY_VERSION, "proof_path": "", "proof_sha256": "",
                "checks": [{"gate": "verifiable_receipt", "ok": False, "detail": "missing proof_path"}],
                "reasons": ["AXIOM0_MISSING_PROOF: coprocessor proof/receipt JSON file is required"],
            }
        if not os.path.isfile(rp):
            return {
                "ok": False, "policy": POLICY_VERSION, "proof_path": rp, "proof_sha256": "",
                "checks": [{"gate": "verifiable_receipt", "ok": False, "detail": f"not found: {rp}"}],
                "reasons": [f"AXIOM0_PROOF_NOT_FOUND: proof_path not found on disk ({rp})"],
            }
        try:
            with open(rp, "r", encoding="utf-8") as f:
                raw_text = f.read(1024 * 1024)
            proof_sha = _sha256_file(rp)
            proof_obj = json.loads(raw_text)
        except (OSError, ValueError) as e:
            return {
                "ok": False, "policy": POLICY_VERSION, "proof_path": rp, "proof_sha256": proof_sha,
                "checks": [{"gate": "verifiable_receipt", "ok": False, "detail": str(e)}],
                "reasons": [f"AXIOM0_PROOF_PARSE_FAIL: cannot read/parse JSON proof ({e})"],
            }
    else:
        raw_text = json.dumps(proof_obj, sort_keys=True)
        if rp and os.path.isfile(rp):
            proof_sha = _sha256_file(rp)

    if not isinstance(proof_obj, dict):
        return {
            "ok": False, "policy": POLICY_VERSION, "proof_path": rp, "proof_sha256": proof_sha,
            "checks": [{"gate": "verifiable_receipt", "ok": False, "detail": "root must be JSON object"}],
            "reasons": ["AXIOM0_PROOF_INVALID: proof JSON root must be an object"],
        }

    # Gate 1: AXIOM 0 (Root Prerequisite — Asymmetry of Irreversible Ruin + Blast-Radius Bound)
    ax0_sec = proof_obj.get("axiom0") if isinstance(proof_obj.get("axiom0"), dict) else {}
    ax0_ok_flag = (ax0_sec.get("verified") is True) or (proof_obj.get("axiom0_verified") is True)
    blast_raw = (
        ax0_sec.get("blast_radius_bound")
        or ax0_sec.get("blast_radius_proof")
        or proof_obj.get("axiom0_blast_radius")
        or proof_obj.get("blast_radius_bound")
        or proof_obj.get("blast_radius_proof")
    )
    if isinstance(blast_raw, dict):
        blast_str = json.dumps(blast_raw, sort_keys=True)
    else:
        blast_str = str(blast_raw or "").strip()
    ax0_errs = []
    if not ax0_ok_flag:
        ax0_errs.append("axiom0.verified must be boolean true")
    if len(blast_str) < 8:
        ax0_errs.append("explicit blast_radius_bound / blast_radius_proof is required")
    if ax0_sec.get("soft_override") is True or proof_obj.get("soft_override") is True:
        ax0_errs.append("AXIOM0_SOFT_OVERRIDE_FORBIDDEN: soft_override=true is illegal under Axiom 0")
    if ax0_sec.get("fail_closed") is False or proof_obj.get("fail_closed") is False:
        ax0_errs.append("AXIOM0_NOT_FAIL_CLOSED: fail_closed must not be false")
    if ax0_sec.get("irreversible_ruin_blocked") is False:
        ax0_errs.append("AXIOM0_RUIN_UNBLOCKED: irreversible_ruin_blocked=false")
    checks.append({"gate": "axiom0", "ok": not ax0_errs, "blast_radius_bound": blast_str[:240], "errors": ax0_errs})
    if ax0_errs:
        reasons.append("AXIOM0_GATE_FAIL: " + "; ".join(ax0_errs))

    # Gate 2: FORMAL AXIOMATICS GROUNDING
    axm_sec = proof_obj.get("axiomatics") if isinstance(proof_obj.get("axiomatics"), dict) else {}
    axm_grounded = (axm_sec.get("grounded") is True) or (proof_obj.get("axiomatics_grounded") is True)
    axioms_raw = axm_sec.get("axioms") if isinstance(axm_sec.get("axioms"), list) else (
        proof_obj.get("axioms") if isinstance(proof_obj.get("axioms"), list) else []
    )
    norm_axioms = []
    for item in axioms_raw:
        if isinstance(item, str) and item.strip():
            norm_axioms.append(item.strip()[:240])
        elif isinstance(item, dict):
            aid_s = str(item.get("id") or "").strip()
            stmt_s = str(item.get("statement") or item.get("rule") or item.get("text") or "").strip()
            if aid_s or stmt_s:
                norm_axioms.append(f"{aid_s}: {stmt_s}".strip(": ")[:240])
    spec_path = str(axm_sec.get("spec_path") or proof_obj.get("axiomatics_spec_path") or "").strip()
    spec_sha_in = str(axm_sec.get("spec_sha256") or proof_obj.get("axiomatics_spec_sha256") or "").strip().lower()
    spec_sha_actual = ""
    axm_errs = []
    if not axm_grounded:
        axm_errs.append("axiomatics.grounded must be boolean true")
    if not norm_axioms:
        axm_errs.append("axiomatics.axioms must list >=1 explicit formal axiom")
    else:
        has_a0 = any(re.search(r"\b(?:a0|axiom\s*0|axiom0|irreversible\s+ruin|blast[-_\s]?radius)\b", a, re.I) for a in norm_axioms)
        if not has_a0:
            axm_errs.append("axiomatics.axioms must explicitly include an Axiom 0 / blast-radius axiom clause")
    if spec_path:
        if not os.path.isfile(spec_path):
            axm_errs.append(f"axiomatics.spec_path not found on disk: {spec_path}")
        else:
            spec_sha_actual = _sha256_file(spec_path)
            if spec_sha_in and not spec_sha_actual.startswith(spec_sha_in):
                axm_errs.append(f"axiomatics.spec_sha256 mismatch (actual={spec_sha_actual[:16]} expected={spec_sha_in[:16]})")
    checks.append({
        "gate": "axiomatics", "ok": not axm_errs, "axioms_count": len(norm_axioms),
        "spec_path": spec_path, "spec_sha256": spec_sha_actual, "errors": axm_errs,
    })
    if axm_errs:
        reasons.append("AXIOMATICS_GATE_FAIL: " + "; ".join(axm_errs))

    # Gate 3: AXIOM FORMAL / MECHANICAL VERIFICATION
    ax_sec = proof_obj.get("axiom") if isinstance(proof_obj.get("axiom"), dict) else {}
    ax_verified = (ax_sec.get("verified") is True) or (proof_obj.get("axiom_verified") is True)
    ax_errs = []
    if not ax_verified:
        ax_errs.append("axiom.verified must be boolean true")
    violations = ax_sec.get("violations") if "violations" in ax_sec else proof_obj.get("axiom_violations", 0)
    try:
        if int(violations or 0) != 0:
            ax_errs.append(f"axiom.violations={violations} (must be 0)")
    except (TypeError, ValueError):
        ax_errs.append(f"axiom.violations invalid ({violations!r})")
    sorry_cnt = ax_sec.get("sorry_count") if "sorry_count" in ax_sec else proof_obj.get("sorry_count", 0)
    try:
        if int(sorry_cnt or 0) != 0:
            ax_errs.append(f"axiom.sorry_count={sorry_cnt} (must be 0)")
    except (TypeError, ValueError):
        ax_errs.append(f"axiom.sorry_count invalid ({sorry_cnt!r})")
    failed_ax = ax_sec.get("failed_axioms") if isinstance(ax_sec.get("failed_axioms"), list) else (
        proof_obj.get("failed_axioms") if isinstance(proof_obj.get("failed_axioms"), list) else []
    )
    if failed_ax:
        ax_errs.append(f"axiom.failed_axioms non-empty ({len(failed_ax)})")
    ph_m = _PROOF_PLACEHOLDER_RX.search(raw_text)
    if ph_m:
        ax_errs.append(f"forbidden placeholder token in proof: {ph_m.group(0)!r}")
    checks.append({"gate": "axiom_verified", "ok": not ax_errs, "errors": ax_errs})
    if ax_errs:
        reasons.append("AXIOM_VERIFY_FAIL: " + "; ".join(ax_errs))

    # Gate 4: DETERMINISTIC NO-SIDE FALSIFIERS
    fals_raw = proof_obj.get("no_side_falsifiers")
    fals_errs = []
    norm_fals = []
    if not isinstance(fals_raw, list) or not fals_raw:
        fals_errs.append("no_side_falsifiers must be a non-empty list (>=1 deterministic NO-side falsifier)")
    else:
        for idx, item in enumerate(fals_raw):
            if not isinstance(item, dict):
                fals_errs.append(f"no_side_falsifiers[{idx}] must be an object with id/passed")
                continue
            fid = str(item.get("id") or item.get("name") or f"NF-{idx + 1}").strip()[:80]
            if item.get("deterministic") is False:
                fals_errs.append(f"falsifier {fid} is non-deterministic (deterministic=false)")
            st_u = str(item.get("status") or "").strip().upper()
            passed_ok = (item.get("passed") is True) or (item.get("ok") is True) or (st_u in ("PASS", "PASSED", "OK"))
            if not passed_ok or item.get("passed") is False or st_u in ("FAIL", "FAILED", "ERROR"):
                fals_errs.append(f"falsifier {fid} did not pass")
            else:
                norm_fals.append({"id": fid, "description": str(item.get("description") or "")[:160], "passed": True})
    if proof_obj.get("no_side_falsifiers_passed") is False:
        fals_errs.append("no_side_falsifiers_passed=false")
    if int(proof_obj.get("falsifier_failures") or 0) != 0:
        fals_errs.append(f"falsifier_failures={proof_obj.get('falsifier_failures')} (must be 0)")
    checks.append({"gate": "no_side_falsifiers", "ok": not fals_errs, "passed_count": len(norm_fals), "errors": fals_errs})
    if fals_errs:
        reasons.append("NO_SIDE_FALSIFIER_FAIL: " + "; ".join(fals_errs))

    # Gate 5: STRICT TOGGLE-OFF PARITY
    top_raw = proof_obj.get("toggle_off_parity")
    top_sec = top_raw if isinstance(top_raw, dict) else {}
    top_ok = (
        (top_raw is True)
        or (top_sec.get("ok") is True)
        or (proof_obj.get("toggle_off_parity_ok") is True)
    )
    top_errs = []
    if not top_ok:
        top_errs.append("toggle_off_parity.ok must be boolean true")
    if top_sec.get("default_off") is False or proof_obj.get("default_off") is False:
        top_errs.append("default_off=false forbidden on uncertified coprocessor activation")
    diff_raw = top_sec.get("toggle_off_diff")
    if diff_raw is None:
        diff_raw = top_sec.get("diff")
    if diff_raw is None:
        diff_raw = proof_obj.get("toggle_off_diff")
    if diff_raw is None and isinstance(proof_obj.get("metrics"), dict):
        diff_raw = proof_obj["metrics"].get("toggle_off_diff")
    toggle_diff = 0.0
    if diff_raw is not None:
        try:
            toggle_diff = float(diff_raw)
            if not math.isfinite(toggle_diff) or abs(toggle_diff) > 0.0:
                top_errs.append(f"toggle_off_diff={diff_raw} (must be exact 0.0 for strict Toggle-OFF parity)")
        except (TypeError, ValueError):
            top_errs.append(f"toggle_off_diff invalid ({diff_raw!r})")
    checks.append({"gate": "toggle_off_parity", "ok": not top_errs, "toggle_off_diff": toggle_diff, "errors": top_errs})
    if top_errs:
        reasons.append("TOGGLE_OFF_PARITY_FAIL: " + "; ".join(top_errs))

    # Gate 6: VERIFIABLE RECEIPT + HUB ATTEST + JOB EXIT-0 + ARTIFACT SHA-256s
    rec_errs = []
    eff_aid = (attest_id or proof_obj.get("attest_id") or "").strip()
    eff_jid = (job_id or proof_obj.get("job_id") or "").strip()
    if require_attest:
        if not eff_aid:
            rec_errs.append("passing sb attest receipt (att-...) is required")
        else:
            arow = store.one("SELECT id, ok FROM attests WHERE id=?", (eff_aid,))
            if not arow or not arow["ok"]:
                rec_errs.append(f"attest {eff_aid!r} missing or ok=0 in Switchboard")
    if eff_jid:
        jrow = store.one("SELECT id, state, exit_code FROM jobs WHERE id=?", (eff_jid,))
        if not jrow:
            rec_errs.append(f"job {eff_jid!r} not found in Switchboard")
        elif jrow["state"] not in ("finished", "done"):
            rec_errs.append(f"job {eff_jid} state={jrow['state']} (must be finished)")
        elif jrow.get("exit_code") != 0:
            rec_errs.append(f"job {eff_jid} exit_code={jrow.get('exit_code')} (must be 0)")
    art_shas = proof_obj.get("artifact_sha256s") if isinstance(proof_obj.get("artifact_sha256s"), dict) else {}
    verified_arts = {}
    for apath, exp_sha in art_shas.items():
        ap = str(apath or "").strip()
        es = str(exp_sha or "").strip().lower()
        if not ap:
            continue
        if not os.path.isfile(ap):
            rec_errs.append(f"artifact missing on disk: {ap}")
            continue
        got_sha = _sha256_file(ap)
        if es and not got_sha.startswith(es):
            rec_errs.append(f"artifact SHA-256 mismatch on {os.path.basename(ap)} (actual={got_sha[:16]} expected={es[:16]})")
        else:
            verified_arts[ap] = got_sha
    checks.append({
        "gate": "verifiable_receipt", "ok": not rec_errs,
        "proof_sha256": proof_sha, "attest_id": eff_aid, "job_id": eff_jid,
        "artifacts_verified": len(verified_arts), "errors": rec_errs,
    })
    if rec_errs:
        reasons.append("VERIFIABLE_RECEIPT_FAIL: " + "; ".join(rec_errs))

    return {
        "ok": len(reasons) == 0,
        "policy": POLICY_VERSION,
        "project": project,
        "proof_path": rp,
        "proof_sha256": proof_sha,
        "spec_path": spec_path,
        "spec_sha256": spec_sha_actual,
        "attest_id": eff_aid,
        "job_id": eff_jid,
        "axiom0_blast_radius": blast_str[:400],
        "axioms": norm_axioms,
        "no_side_falsifiers": norm_fals,
        "toggle_off_diff": toggle_diff,
        "artifact_sha256s": verified_arts,
        "checks": checks,
        "reasons": reasons,
    }


def _cert_view(row):
    return {
        "id": row["id"],
        "project": row["project"],
        "coprocessor_id": row["coprocessor_id"],
        "coprocessor_class": row["coprocessor_class"],
        "status": row["status"],
        "proof_path": row["proof_path"],
        "proof_sha256": row["proof_sha256"],
        "spec_path": row["spec_path"] or "",
        "spec_sha256": row["spec_sha256"] or "",
        "attest_id": row["attest_id"],
        "job_id": row["job_id"] or "",
        "axiom0_blast_radius": row["axiom0_blast_radius"],
        "axioms": _json_loads(row["axioms_json"], []),
        "no_side_falsifiers": _json_loads(row["falsifiers_json"], []),
        "toggle_off_diff": float(row["toggle_off_diff"] or 0.0),
        "artifact_sha256s": _json_loads(row["artifact_sha256s_json"], {}),
        "note": row["note"] or "",
        "actor": row["actor"] or "",
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"] or "",
        "revoke_reason": row["revoke_reason"] or "",
        "revoked_by": row["revoked_by"] or "",
    }


def verify_and_register(store, project, b, *, actor="owner"):
    """Fail-closed Host verification and registration of an immutable coprocessor Axiom 0 certificate (`axc-...`)."""
    ensure_schema(store)
    proj = (project or "").strip()
    if not proj:
        raise ValueError("project is required")
    rp = (b.get("proof_path") or b.get("proof") or b.get("receipt_path") or "").strip()
    aid = (b.get("attest_id") or b.get("attest") or "").strip()
    jid = (b.get("job_id") or b.get("job") or "").strip()
    val = validate_proof(store, proj, proof_path=rp, attest_id=aid, job_id=jid, require_attest=True)
    if not val["ok"]:
        raise ValueError("COPROCESSOR_AXIOM0_VERIFY_FAIL: " + "; ".join(val["reasons"]))

    # Allow coprocessor_id / class from CLI body or inside proof JSON
    proof_obj = {}
    if rp and os.path.isfile(rp):
        try:
            with open(rp, "r", encoding="utf-8") as f:
                proof_obj = json.loads(f.read(1024 * 1024))
        except (OSError, ValueError):
            proof_obj = {}
    cid = _norm_id(b.get("coprocessor_id") or b.get("name") or proof_obj.get("coprocessor_id"), "coprocessor_id")
    ccls = _norm_class(b.get("coprocessor_class") or b.get("class") or proof_obj.get("coprocessor_class"))
    note = (b.get("note") or "").strip()[:400]
    ts = now()

    with _LOCK:
        # Idempotent if exact same (project, coprocessor_id, proof_sha256, attest_id) is already active
        dup = store.one(
            "SELECT * FROM coprocessor_axiom_certs "
            "WHERE project=? AND coprocessor_id=? AND proof_sha256=? AND attest_id=? AND status='verified' "
            "ORDER BY created_at DESC LIMIT 1",
            (proj, cid, val["proof_sha256"], val["attest_id"]),
        )
        if dup:
            out = _cert_view(dup)
            out["idempotent"] = True
            out["checks"] = val["checks"]
            return out
        cert_id = f"axc-{secrets.token_hex(4)}"
        store.x(
            "INSERT INTO coprocessor_axiom_certs("
            "id,project,coprocessor_id,coprocessor_class,status,proof_path,proof_sha256,spec_path,spec_sha256,"
            "attest_id,job_id,axiom0_blast_radius,axioms_json,falsifiers_json,toggle_off_diff,artifact_sha256s_json,"
            "note,actor,created_at,revoked_at,revoke_reason,revoked_by) "
            "VALUES(?,?,?,?,'verified',?,?,?,?,?,?,?,?,?,?,?,?,?,?,'','','')",
            (
                cert_id, proj, cid, ccls, rp, val["proof_sha256"],
                val["spec_path"], val["spec_sha256"], val["attest_id"], val["job_id"],
                val["axiom0_blast_radius"], json.dumps(val["axioms"]),
                json.dumps(val["no_side_falsifiers"]), float(val["toggle_off_diff"]),
                json.dumps(val["artifact_sha256s"], sort_keys=True),
                note, actor, ts,
            ),
        )
        row = store.one("SELECT * FROM coprocessor_axiom_certs WHERE id=?", (cert_id,))
    out = _cert_view(row)
    out["idempotent"] = False
    out["checks"] = val["checks"]
    return out


def check_cert_live(store, cert_id, *, project=None):
    """Re-verify an issued `axc-...` certificate against live disk SHA-256s and Hub attest status (fail-closed)."""
    ensure_schema(store)
    cid = (cert_id or "").strip()
    if not cid:
        return {"ok": False, "reasons": ["missing axiom_cert_id"]}
    row = store.one("SELECT * FROM coprocessor_axiom_certs WHERE id=?", (cid,))
    if not row:
        return {"ok": False, "cert_id": cid, "reasons": [f"UNKNOWN_AXIOM_CERT: {cid!r} not found"]}
    if project and row["project"] != project:
        return {"ok": False, "cert_id": cid, "reasons": [f"AXIOM_CERT_PROJECT_MISMATCH: {cid} belongs to {row['project']!r}, not {project!r}"]}
    if row["status"] != "verified":
        return {"ok": False, "cert_id": cid, "reasons": [f"AXIOM_CERT_REVOKED: {cid} status={row['status']} ({row['revoke_reason']})"]}

    reasons = []
    # Re-verify proof file disk SHA-256 (anti-tamper / zero silent drift)
    rp = row["proof_path"]
    if not rp or not os.path.isfile(rp):
        reasons.append(f"COPROCESSOR_AXIOM_PROOF_MISSING: {rp!r} missing on disk")
    else:
        got = _sha256_file(rp)
        if got != row["proof_sha256"]:
            reasons.append(f"COPROCESSOR_AXIOM_PROOF_DRIFT: {rp} sha={got[:16]} != certified {row['proof_sha256'][:16]}")
    if row["spec_path"] and row["spec_sha256"]:
        if not os.path.isfile(row["spec_path"]):
            reasons.append(f"COPROCESSOR_AXIOM_SPEC_MISSING: {row['spec_path']!r}")
        else:
            sgot = _sha256_file(row["spec_path"])
            if sgot != row["spec_sha256"]:
                reasons.append(f"COPROCESSOR_AXIOM_SPEC_DRIFT: {row['spec_path']} sha={sgot[:16]} != {row['spec_sha256'][:16]}")
    arow = store.one("SELECT id, ok FROM attests WHERE id=?", (row["attest_id"],))
    if not arow or not arow["ok"]:
        reasons.append(f"AXIOM_CERT_ATTEST_INVALID: attest {row['attest_id']!r} missing or ok=0")
    art_shas = _json_loads(row["artifact_sha256s_json"], {})
    for ap, exp in art_shas.items():
        if not os.path.isfile(ap):
            reasons.append(f"COPROCESSOR_ARTIFACT_MISSING: {ap}")
        elif _sha256_file(ap) != exp:
            reasons.append(f"COPROCESSOR_ARTIFACT_DRIFT: {os.path.basename(ap)}")
    return {"ok": not reasons, "cert_id": cid, "cert": _cert_view(row), "reasons": reasons}


def find_valid_cert(store, project, *, cert_id="", coprocessor_id="", name="", division="", argv=()):
    """Resolve and live-verify an active `axc-...` certificate by explicit ID or matching coprocessor_id."""
    ensure_schema(store)
    if (cert_id or "").strip():
        return check_cert_live(store, cert_id, project=project or None)
    if not project:
        return {"ok": False, "reasons": ["no axiom_cert_id provided"]}
    rows = store.q(
        "SELECT * FROM coprocessor_axiom_certs WHERE project=? AND status='verified' ORDER BY created_at DESC",
        (project,),
    )
    if not rows:
        return {"ok": False, "reasons": [f"no verified coprocessor Axiom 0 certificate registered on project {project!r}"]}
    cid_l = (coprocessor_id or "").strip().lower()
    hay = f"{name or ''} {division or ''} {' '.join(str(a) for a in (argv or ()))}".lower()
    candidates = []
    for r in rows:
        rcid = (r["coprocessor_id"] or "").lower()
        if cid_l and rcid == cid_l:
            candidates.insert(0, r)
        elif rcid and (rcid in hay or rcid.replace("-", "_") in hay or rcid.replace("_", "-") in hay):
            candidates.append(r)
    if not candidates:
        return {"ok": False, "reasons": [f"no matching verified Axiom 0 certificate found for target {name or division or coprocessor_id!r} on {project!r}"]}
    last_err = None
    for c in candidates:
        res = check_cert_live(store, c["id"], project=project)
        if res["ok"]:
            return res
        last_err = res
    return last_err or {"ok": False, "reasons": ["no live-valid Axiom 0 certificate matched"]}


def enforce_launch_gate(store, project, *, name="", argv=(), division="", axiom_cert_id="",
                        receipt_path="", attest_id="", env=None, raise_on_fail=True):
    """Unconditional stack-wide launch gate on `sb run` & `sb chain add` (ZERO EXCEPTIONS across all projects)."""
    ensure_schema(store)
    bypass = _check_bypass_attempt(name=name, argv=argv, env=env)
    if bypass:
        msg = (
            f"COPROCESSOR_AXIOM0_BYPASS_FORBIDDEN: explicit Axiom 0 / Axiomatics / Toggle-OFF bypass ({bypass!r}) "
            f"is categorically prohibited across the entire Switchboard stack (Owner Hard Invariant 2026-12-28 10:36-10:37 PST)."
        )
        if raise_on_fail:
            raise ValueError(msg)
        return {"applicable": True, "ok": False, "reasons": [msg]}

    env_texts = [f"{k}={v}" for k, v in (env or {}).items()] if isinstance(env, dict) else []
    if not is_coprocessor_target(name=name, division=division, argv=argv, extra_texts=env_texts):
        return {"applicable": False, "ok": True, "reasons": []}

    hay = " ".join([str(name or ""), " ".join(str(a) for a in (argv or ())), *env_texts])
    hay_norm = re.sub(r"[_-]+", " ", hay)
    is_ship = bool(_SHIP_PUSH_RX.search(hay) or _SHIP_PUSH_RX.search(hay_norm))
    is_activate = bool(_ACTIVATION_OR_SHIP_RX.search(hay) or _ACTIVATION_OR_SHIP_RX.search(hay_norm))
    is_offline_verify = bool(_OFFLINE_VERIFY_RX.search(hay) or _OFFLINE_VERIFY_RX.search(hay_norm)) and not is_ship

    if not is_activate or is_offline_verify:
        return {
            "applicable": True, "activation": False, "ok": True, "reasons": [],
            "notice": "Coprocessor offline/verification run permitted; activation, promotion, or shipping requires `sb axiom verify`.",
        }

    # Activation / blast-radius widening / serving / shipping -> FAIL CLOSED unless live-verified axc-... cert passes!
    cert_res = find_valid_cert(store, project or "", cert_id=axiom_cert_id, name=name, division=division, argv=argv)
    if cert_res["ok"]:
        return {"applicable": True, "activation": True, "ok": True, "cert_id": cert_res["cert_id"], "reasons": []}

    # Also allow inline verified proof_path + attest_id if both pass full 6-gate mechanical validation
    if receipt_path and attest_id:
        pv = validate_proof(store, project or "", proof_path=receipt_path, attest_id=attest_id, require_attest=True)
        if pv["ok"]:
            return {"applicable": True, "activation": True, "ok": True, "proof_sha256": pv["proof_sha256"], "reasons": []}
        cert_reasons = cert_res.get("reasons") or []
        cert_reasons = [*cert_reasons, *pv["reasons"]]
    else:
        cert_reasons = cert_res.get("reasons") or ["missing verified Axiom 0 certificate"]

    msg = (
        f"COPROCESSOR_AXIOM0_ACTIVATION_BLOCK: coprocessor activation/widening/ship for {name!r} refused — "
        f"Axiom 0 + Axiomatics + Axiom formal verification, deterministic NO-side falsifiers, strict Toggle-OFF parity, "
        f"and passing sb attest are MANDATORY with ZERO EXCEPTIONS ({'; '.join(cert_reasons[:4])}). "
        f"Verify first via `sb axiom verify <coprocessor_id> --class <cls> --proof <proof.json> --attest att-...`."
    )
    if raise_on_fail:
        raise ValueError(msg)
    return {"applicable": True, "activation": True, "ok": False, "reasons": [msg]}


def enforce_promotion_gate(store, project, *, division="", name="", receipt_path="", attest_id="", job_id="",
                           axiom_cert_id="", receipt_obj=None, raise_on_fail=True):
    """Unconditional stack-wide gate on EVERY coprocessor `[T]` / `[T:CHAMP]` promotion & `host_ingest_receipt`."""
    ensure_schema(store)
    if not is_coprocessor_target(name=name, division=division, receipt_obj=receipt_obj):
        return {"applicable": False, "ok": True, "reasons": []}

    # 1. Active live-verified certificate match
    cert_res = find_valid_cert(
        store, project, cert_id=axiom_cert_id,
        coprocessor_id=(receipt_obj.get("coprocessor_id") if isinstance(receipt_obj, dict) else ""),
        name=name, division=division,
    )
    if cert_res["ok"]:
        return {"applicable": True, "ok": True, "cert_id": cert_res["cert_id"], "reasons": []}

    # 2. Inline proof validation on receipt_path (all 6 gates + attest ok=1 + job exit 0 if present)
    pv = validate_proof(
        store, project, proof_path=receipt_path, proof_obj=(None if receipt_path else receipt_obj),
        attest_id=attest_id, job_id=job_id, require_attest=True,
    )
    if pv["ok"]:
        return {"applicable": True, "ok": True, "proof_sha256": pv["proof_sha256"], "checks": pv["checks"], "reasons": []}

    reasons = [
        f"COPROCESSOR_AXIOM0_PROMOTION_BLOCK: {project}/{division}/{name} cannot promote to [T]/[T:CHAMP] without "
        f"Host-verified Axiom 0 + Axiomatics + Axiom proof (NO EXCEPTIONS): " + "; ".join(pv["reasons"][:4])
    ]
    if raise_on_fail:
        raise ValueError(reasons[0])
    return {"applicable": True, "ok": False, "checks": pv.get("checks", []), "reasons": reasons}


def enforce_publish_gate(store, project, *, name="", argv=(), repo_path="", receipt_path="",
                         attest_id="", axiom_cert_id="", outgoing=()):
    """Fail-closed coprocessor Axiom 0 check for `league.publish_check` and post-ingest publish hooks."""
    ensure_schema(store)
    receipt_obj = None
    if receipt_path and os.path.isfile(receipt_path):
        try:
            with open(receipt_path, "r", encoding="utf-8") as f:
                o = json.loads(f.read(512 * 1024))
                if isinstance(o, dict):
                    receipt_obj = o
        except (OSError, ValueError):
            receipt_obj = None
    if not is_coprocessor_target(name=name, argv=argv, receipt_obj=receipt_obj, extra_texts=list(outgoing or ())):
        return {"gate": "coprocessor_axiom0", "applicable": False, "ok": True, "reasons": []}

    cert_res = find_valid_cert(store, project, cert_id=axiom_cert_id, name=name, argv=argv)
    if cert_res["ok"]:
        return {"gate": "coprocessor_axiom0", "applicable": True, "ok": True, "cert_id": cert_res["cert_id"], "reasons": []}
    if receipt_path:
        pv = validate_proof(store, project, proof_path=receipt_path, attest_id=attest_id, require_attest=True)
        if pv["ok"]:
            return {"gate": "coprocessor_axiom0", "applicable": True, "ok": True, "proof_sha256": pv["proof_sha256"], "reasons": []}
        why = "; ".join(pv["reasons"][:4])
    else:
        why = "; ".join(cert_res.get("reasons") or ["missing verified Axiom 0 certificate"])
    return {
        "gate": "coprocessor_axiom0", "applicable": True, "ok": False,
        "reasons": [f"COPROCESSOR_AXIOM0_PUBLISH_BLOCK: cannot ship/publish coprocessor without Host-verified Axiom 0 + Axiomatics + Axiom cert ({why})"],
    }


def list_certs(store, project=None, *, include_revoked=False):
    """List Host-registered coprocessor Axiom 0 certificates across one project or the entire stack."""
    ensure_schema(store)
    sql = "SELECT * FROM coprocessor_axiom_certs"
    conds, params = [], []
    if project:
        conds.append("project=?")
        params.append(project)
    if not include_revoked:
        conds.append("status='verified'")
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY created_at DESC"
    rows = store.q(sql, tuple(params))
    certs = [_cert_view(r) for r in rows]
    return {
        "policy": POLICY_VERSION,
        "enforced": True,
        "exceptions_allowed": False,
        "project": project or "*",
        "count": len(certs),
        "certs": certs,
    }


def get_cert(store, cert_id_or_coproc, *, project=None, live_check=True):
    """Fetch one certificate by `axc-...` ID or latest verified `coprocessor_id`, optionally re-verifying disk SHA-256."""
    ensure_schema(store)
    key = (cert_id_or_coproc or "").strip()
    if not key:
        raise ValueError("cert_id or coprocessor_id is required")
    row = store.one("SELECT * FROM coprocessor_axiom_certs WHERE id=?", (key,))
    if not row and project:
        row = store.one(
            "SELECT * FROM coprocessor_axiom_certs WHERE project=? AND coprocessor_id=? ORDER BY (status='verified') DESC, created_at DESC LIMIT 1",
            (project, key),
        )
    if not row:
        row = store.one(
            "SELECT * FROM coprocessor_axiom_certs WHERE coprocessor_id=? ORDER BY (status='verified') DESC, created_at DESC LIMIT 1",
            (key,),
        )
    if not row:
        raise LookupError(f"unknown coprocessor axiom cert {key!r}")
    if project and row["project"] != project:
        raise LookupError(f"cert {row['id']!r} not in project {project!r}")
    out = _cert_view(row)
    if live_check:
        lc = check_cert_live(store, row["id"], project=row["project"])
        out["live_ok"] = lc["ok"]
        out["live_reasons"] = lc["reasons"]
    return out


def revoke_cert(store, project, cert_id, *, reason="", actor="owner"):
    """Fail-closed revocation of a coprocessor Axiom 0 certificate."""
    ensure_schema(store)
    cid = (cert_id or "").strip()
    if not cid:
        raise ValueError("cert_id is required")
    with _LOCK:
        row = store.one("SELECT * FROM coprocessor_axiom_certs WHERE id=?", (cid,))
        if not row:
            raise LookupError(f"unknown coprocessor axiom cert {cid!r}")
        if project and row["project"] != project:
            raise LookupError(f"cert {cid!r} does not belong to project {project!r}")
        ts = now()
        rsn = (reason or "revoked").strip()[:300]
        store.x(
            "UPDATE coprocessor_axiom_certs SET status='revoked', revoked_at=?, revoke_reason=?, revoked_by=? WHERE id=?",
            (ts, rsn, actor, cid),
        )
        updated = store.one("SELECT * FROM coprocessor_axiom_certs WHERE id=?", (cid,))
    return _cert_view(updated)
