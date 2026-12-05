#!/usr/bin/env python3
"""Switchboard V2 Hardened Gate 10: Pure-Deterministic (<1s, 0 LLM Tokens) GitHub Auto-Stager.

Security-hardened standalone release closing all v1 audit bypasses:
  - Strict path containment: rejects absolute paths, '..', drive letters, backslashes,
    NUL bytes, symlinks at any ancestor or leaf (enforced via O_NOFOLLOW + is_relative_to).
  - Extension-agnostic scanning: scans EVERY non-PNG file regardless of extension (.env, .sh,
    .html, .tex, .svg, extensionless) using bounded raw-byte reads and rejects arbitrary
    non-allowlisted binary blobs (explicit safe-binary allowlist: .png only).
  - Strict full PNG parser: verifies 8-byte signature, chunk length/EOF bounds, ASCII chunk
    types, CRC-32 per chunk, IHDR/IEND framing with zero trailing bytes, and rejects tEXt,
    zTXt, iTXt, and eXIf metadata chunks.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Sequence

MAX_BINARY_BYTES = 5 * 1024 * 1024  # 5 MiB hard ceiling
VALID_AUDIT_VERDICTS = frozenset({"PASS", "PASS WITH CAVEATS"})
VAULT_CLEARANCES = frozenset({"SAFE_FOR_PRIVATE_VAULT"})
PUBLIC_CLEARANCES = frozenset({"SAFE_FOR_PUBLIC_SHARE", "SAFE_FOR_PUBLIC_LEDGER"})

SAFE_BINARY_EXTENSIONS = frozenset({".png"})
FORBIDDEN_PNG_CHUNKS = frozenset({"tEXt", "zTXt", "iTXt", "eXIf"})
PROHIBITED_BINARY_EXTENSIONS = frozenset(
    {
        ".safetensors",
        ".gguf",
        ".pt",
        ".pth",
        ".bin",
        ".ckpt",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".so",
        ".o",
        ".olean",
        ".sqlite",
        ".db",
        ".pyc",
        ".pyo",
        ".exe",
        ".dll",
        ".dylib",
        ".wasm",
    }
)
CLUTTER_NAMES = frozenset({"__pycache__", ".coverage", ".pytest_cache", ".DS_Store"})

_PAT_PREFIX_GH = "gh" + "p_"
_PAT_PREFIX_GH_FINE = "github_" + "pat_"
_PAT_PREFIX_HF = "h" + "f_"
_PAT_PREFIX_AWS = "AK" + "IA"
_PEM_HEAD = "-----BEGIN [A-Z ]*PRIVATE" + " KEY-----"

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_pat", re.compile(rf"\b(?:{_PAT_PREFIX_GH}[A-Za-z0-9]{{20,}}|{_PAT_PREFIX_GH_FINE}[A-Za-z0-9_]{{20,}})\b")),
    ("api_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("hf_token", re.compile(rf"\b{_PAT_PREFIX_HF}[A-Za-z0-9]{{20,}}\b")),
    ("aws_access_key", re.compile(rf"\b{_PAT_PREFIX_AWS}[0-9A-Z]{{16}}\b")),
    ("private_key_pem", re.compile(_PEM_HEAD)),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}\b")),
    ("bearer_secret", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{24,}\b")),
    ("hardcoded_password", re.compile(r"(?i)\b(?:api_secret|password|passwd)\s*[:=]\s*['\"][^'\"]{8,}['\"]")),
)

_BLOCKED_ROOT_DIRS = ("home", "mnt", "tmp")
_ABS_LOCAL_PATH_RE = re.compile(r"/(?:" + "|".join(_BLOCKED_ROOT_DIRS) + r")/[A-Za-z0-9_.-]+")

PUBLIC_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("abs_local_path", _ABS_LOCAL_PATH_RE),
    ("internal_job_id", re.compile(r"\b(?:job-\d{10}-[0-9a-f]{6}|gpu-\d{8}T\d{6}Z-[0-9a-f]{8})\b")),
    ("internal_receipt_id", re.compile(r"\batt-[0-9a-f]{8}\b")),
    ("internal_queue_ref", re.compile(r"(?i)\bqueue\s*#\d{3,}\b")),
)

DESLOP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("antithesis_cliche", re.compile(r"(?i)\bthis\s+isn'?t\s+[^.\n]{2,50}(?:--|—)\s*it'?s\b")),
    ("dramatic_signpost", re.compile(r"(?i)\b(?:and\s+here'?s\s+the\s+kicker|sounds\s+obvious,\s+right\?)")),
    ("padding_adjective", re.compile(r"(?i)\b(?:rock-solid|groundbreaking|game-changing|revolutionary|seamlessly)\b")),
    ("ai_filler_opener", re.compile(r"(?im)^\s*(?:delving\s+into|in\s+conclusion,)\b")),
)


@dataclass(frozen=True)
class AuditReceipt:
    """Audited track clearance record supplied to Gate 10."""

    track_id: str
    track_dir: Path
    audit_verdict: str  # "PASS" | "PASS WITH CAVEATS" | "FAIL"
    vault_clearance: str  # "SAFE_FOR_PRIVATE_VAULT" | "DENIED"
    public_clearance: str  # "SAFE_FOR_PUBLIC_SHARE" | "SAFE_FOR_PUBLIC_LEDGER" | "DENIED"
    author_agent: str
    auditor_agent: str
    author_family: str
    auditor_family: str
    summary: str
    metrics: dict[str, Any]


@dataclass(frozen=True)
class StageResult:
    """Deterministic Gate 10 staging outcome and owner-board PUSH_GO projection."""

    track_id: str
    push_go: bool
    push_go_vault: bool
    push_go_public: bool
    blocking_reasons: tuple[str, ...]
    verified_file_count: int
    staged_manifest_sha256: str | None
    llm_tokens_used: int
    elapsed_ms: float


def validate_safe_relpath(rel_name: str) -> tuple[PurePosixPath | None, str | None]:
    """Validate a manifest relative path against traversal, absolute paths, drives, and NULs."""
    if not rel_name or "\x00" in rel_name:
        return None, "invalid_path_empty_or_nul"
    if "\\" in rel_name or rel_name.startswith("/"):
        return None, f"unsafe_path_separator_or_abs:{rel_name}"
    win_p = PureWindowsPath(rel_name)
    if win_p.drive or any(":" in part for part in win_p.parts):
        return None, f"unsafe_path_drive_colon:{rel_name}"
    raw_segments = rel_name.split("/")
    for seg in raw_segments:
        if seg in ("", ".", ".."):
            return None, f"unsafe_path_traversal:{rel_name}"
    posix_p = PurePosixPath(*raw_segments)
    return posix_p, None


def _open_regular_nofollow_bytes(path: Path, max_bytes: int) -> tuple[bytes | None, int, str | None]:
    """Atomically open a regular non-symlink file with O_NOFOLLOW|O_NONBLOCK and read bounded bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        return None, 0, f"nofollow_open_failed:{exc.errno}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, 0, "not_regular_file"
        size = int(st.st_size)
        if size > max_bytes:
            return None, size, f"oversized_file:{size}B>{max_bytes}B"
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            buf = os.read(fd, min(65536, remaining))
            if not buf:
                break
            chunks.append(buf)
            remaining -= len(buf)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            return None, len(raw), f"oversized_file:{len(raw)}B>{max_bytes}B"
        return raw, len(raw), None
    finally:
        os.close(fd)


def _ensure_no_symlink_in_path(root_dir: Path, rel_path: PurePosixPath) -> str | None:
    """Verify neither any intermediate directory nor leaf is a symlink and resolved stays inside root."""
    root_resolved = root_dir.resolve(strict=True)
    cur = root_dir
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            return f"symlink_forbidden:{rel_path.as_posix()}"
    try:
        target_resolved = cur.resolve(strict=True)
    except OSError:
        return f"missing_manifest_file:{rel_path.as_posix()}"
    if not target_resolved.is_relative_to(root_resolved):
        return f"path_escapes_root:{rel_path.as_posix()}"
    return None


def parse_and_validate_png_bytes(data: bytes) -> list[str]:
    """Full strict PNG chunk validator: signature, bounds, ASCII types, CRC-32, IHDR/IEND, metadata."""
    if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return ["invalid_png_signature"]

    errors: list[str] = []
    pos = 8
    chunk_index = 0
    saw_ihdr = False
    saw_iend = False
    total_len = len(data)

    while pos < total_len:
        if pos + 12 > total_len:
            errors.append("png_truncated_chunk_header")
            break
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype_bytes = data[pos + 4 : pos + 8]
        if not all((65 <= b <= 90) or (97 <= b <= 122) for b in ctype_bytes):
            errors.append("png_invalid_chunk_type")
            break
        ctype = ctype_bytes.decode("ascii")
        if length > 0x7FFFFFFF or (pos + 12 + length) > total_len:
            errors.append(f"png_truncated_chunk_payload:{ctype}")
            break
        payload = data[pos + 8 : pos + 8 + length]
        expected_crc = struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])[0]
        actual_crc = zlib.crc32(ctype_bytes + payload) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            errors.append(f"png_crc_mismatch:{ctype}")
        if chunk_index == 0:
            if ctype != "IHDR" or length != 13:
                errors.append("png_missing_or_invalid_ihdr")
            else:
                saw_ihdr = True
        if ctype in FORBIDDEN_PNG_CHUNKS:
            errors.append(f"png_forbidden_metadata_chunk:{ctype}")
        pos += 12 + length
        chunk_index += 1
        if ctype == "IEND":
            if length != 0:
                errors.append("png_invalid_iend_length")
            saw_iend = True
            if pos != total_len:
                errors.append("png_trailing_data_after_iend")
            break

    if not saw_ihdr and "png_missing_or_invalid_ihdr" not in errors:
        errors.append("png_missing_or_invalid_ihdr")
    if not saw_iend:
        errors.append("png_missing_iend")
    return errors


def verify_sha256sums_manifest(
    track_dir: Path,
    max_binary_bytes: int = MAX_BINARY_BYTES,
) -> tuple[list[str], dict[str, tuple[str, bytes]]]:
    """Verify SHA256SUMS.txt with strict path containment, symlink refusal, and bounded reads."""
    errors: list[str] = []
    verified: dict[str, tuple[str, bytes]] = {}

    if track_dir.is_symlink():
        return ["track_dir_is_symlink"], verified

    # Walk tree without following symlinks; reject clutter and any symlink anywhere in tree
    disk_files: set[str] = set()
    for cur_root, dirnames, filenames in os.walk(track_dir, followlinks=False):
        cur_p = Path(cur_root)
        for dname in sorted(dirnames):
            dp = cur_p / dname
            rel_d = dp.relative_to(track_dir).as_posix()
            if dname in CLUTTER_NAMES:
                errors.append(f"clutter_detected:{rel_d}")
            if dp.is_symlink():
                errors.append(f"symlink_forbidden:{rel_d}")
        for fname in sorted(filenames):
            fp = cur_p / fname
            rel_f = fp.relative_to(track_dir).as_posix()
            if fname in CLUTTER_NAMES or fp.suffix in (".pyc", ".pyo"):
                errors.append(f"clutter_detected:{rel_f}")
            if fp.is_symlink():
                errors.append(f"symlink_forbidden:{rel_f}")
            else:
                disk_files.add(rel_f)

    manifest = track_dir / "SHA256SUMS.txt"
    if manifest.is_symlink():
        errors.append("symlink_forbidden:SHA256SUMS.txt")
        return errors, verified
    man_bytes, _, man_err = _open_regular_nofollow_bytes(manifest, max_binary_bytes)
    if man_err is not None or man_bytes is None:
        errors.append("missing_SHA256SUMS.txt")
        return errors, verified

    lines = [ln.strip() for ln in man_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if not lines:
        errors.append("empty_SHA256SUMS.txt")
        return errors, verified

    for ln in lines:
        parts = ln.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64 or not all(c in "0123456789abcdefABCDEF" for c in parts[0]):
            errors.append(f"malformed_sha256_row:{ln[:40]}")
            continue
        expected, raw_rel = parts[0].lower(), parts[1].strip()
        safe_rel, path_err = validate_safe_relpath(raw_rel)
        if path_err is not None or safe_rel is None:
            errors.append(path_err or f"unsafe_path:{raw_rel}")
            continue
        rel_str = safe_rel.as_posix()
        if rel_str in verified:
            errors.append(f"duplicate_manifest_entry:{rel_str}")
            continue
        sym_err = _ensure_no_symlink_in_path(track_dir, safe_rel)
        if sym_err is not None:
            errors.append(sym_err)
            continue
        target = track_dir / Path(*safe_rel.parts)
        raw_data, _, read_err = _open_regular_nofollow_bytes(target, max_binary_bytes)
        if read_err is not None or raw_data is None:
            errors.append(f"{read_err}:{rel_str}")
            continue
        actual = hashlib.sha256(raw_data).hexdigest()
        if actual != expected:
            errors.append(f"sha256_mismatch:{rel_str}")
            continue
        verified[rel_str] = (actual, raw_data)

    for rel_f in sorted(disk_files):
        if rel_f != "SHA256SUMS.txt" and rel_f not in verified:
            errors.append(f"unsealed_file:{rel_f}")

    return errors, verified


def _scan_file_content(
    rel_str: str,
    raw_data: bytes,
    public_ok: bool,
    extra_res: Sequence[tuple[str, re.Pattern[str]]],
) -> list[str]:
    """Extension-agnostic content scanner enforcing safe-binary allowlist (.png only)."""
    blockers: list[str] = []
    ext = PurePosixPath(rel_str).suffix.lower()

    if ext in SAFE_BINARY_EXTENSIONS:
        for perr in parse_and_validate_png_bytes(raw_data):
            blockers.append(f"{perr}:{rel_str}")
        return blockers

    if ext in PROHIBITED_BINARY_EXTENSIONS:
        blockers.append(f"prohibited_binary_extension:{rel_str}")
        return blockers

    if b"\x00" in raw_data:
        blockers.append(f"arbitrary_binary_not_allowlisted:{rel_str}")
        return blockers

    # Decode BOTH UTF-8 and latin-1 views so non-UTF8 text cannot hide ASCII secrets/leaks
    text_utf8 = raw_data.decode("utf-8", errors="replace")
    text_latin = raw_data.decode("latin-1")
    views = (text_utf8,) if text_utf8 == text_latin else (text_utf8, text_latin)

    for text in views:
        for name, pat in SECRET_PATTERNS:
            if pat.search(text):
                blockers.append(f"secret_leak:{name}:{rel_str}")
        if public_ok:
            for name, pat in PUBLIC_LEAK_PATTERNS + tuple(extra_res):
                if pat.search(text):
                    blockers.append(f"public_leak:{name}:{rel_str}")
        if ext == ".md":
            for name, pat in DESLOP_PATTERNS:
                if pat.search(text):
                    blockers.append(f"deslop_violation:{name}:{rel_str}")

    return blockers


def _safe_write_staged_tree(
    stage_target: Path,
    verified_files: dict[str, tuple[str, bytes]],
    manifest_bytes: bytes,
) -> None:
    """Write verified in-memory bytes strictly inside stage_target with destination containment checks."""
    stage_target.mkdir(parents=True, exist_ok=True)
    target_root_resolved = stage_target.resolve(strict=True)

    for rel_str in sorted(verified_files):
        safe_rel, path_err = validate_safe_relpath(rel_str)
        if path_err is not None or safe_rel is None:
            raise ValueError(f"Destination path check failed: {rel_str}")
        dst = stage_target / Path(*safe_rel.parts)
        dst_resolved = (target_root_resolved / Path(*safe_rel.parts)).resolve()
        if not dst_resolved.is_relative_to(target_root_resolved):
            raise ValueError(f"Destination escapes staging root: {rel_str}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(verified_files[rel_str][1])

    (stage_target / "SHA256SUMS.txt").write_bytes(manifest_bytes)


def stage_audited_track(
    receipt: AuditReceipt,
    staging_root: Path,
    max_binary_bytes: int = MAX_BINARY_BYTES,
    extra_private_terms: Sequence[str] = (),
) -> StageResult:
    """Run hardened Gate 10 guards deterministically (<1s, 0 LLM tokens) and stage only if 100% clean."""
    t0 = time.perf_counter_ns()
    blockers: list[str] = []

    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", receipt.track_id) or receipt.track_id in (".", ".."):
        blockers.append(f"unsafe_track_id:{receipt.track_id}")
    if receipt.audit_verdict not in VALID_AUDIT_VERDICTS:
        blockers.append(f"invalid_audit_verdict:{receipt.audit_verdict}")
    if not receipt.author_agent or not receipt.auditor_agent or receipt.author_agent == receipt.auditor_agent:
        blockers.append("author_equals_auditor_agent")
    if not receipt.author_family or not receipt.auditor_family or receipt.author_family == receipt.auditor_family:
        blockers.append("author_equals_auditor_family")

    vault_ok = receipt.vault_clearance in VAULT_CLEARANCES
    public_ok = receipt.public_clearance in PUBLIC_CLEARANCES
    if not vault_ok and not public_ok:
        blockers.append("no_valid_clearance")

    verified_files: dict[str, tuple[str, bytes]] = {}
    if not receipt.track_dir.is_dir():
        blockers.append("missing_track_dir")
    else:
        sha_errs, verified_files = verify_sha256sums_manifest(
            receipt.track_dir, max_binary_bytes=max_binary_bytes
        )
        blockers.extend(sha_errs)

    extra_res = [
        (f"private_term:{term}", re.compile(rf"(?i)\b{re.escape(term)}\b"))
        for term in extra_private_terms
        if term.strip()
    ]
    for rel_str in sorted(verified_files):
        _, raw_data = verified_files[rel_str]
        blockers.extend(_scan_file_content(rel_str, raw_data, public_ok=public_ok, extra_res=extra_res))

    if blockers:
        lat_ms = (time.perf_counter_ns() - t0) / 1e6
        return StageResult(
            track_id=receipt.track_id,
            push_go=False,
            push_go_vault=False,
            push_go_public=False,
            blocking_reasons=tuple(dict.fromkeys(blockers)),
            verified_file_count=len(verified_files),
            staged_manifest_sha256=None,
            llm_tokens_used=0,
            elapsed_ms=round(lat_ms, 5),
        )

    man_bytes, _, _ = _open_regular_nofollow_bytes(receipt.track_dir / "SHA256SUMS.txt", max_binary_bytes)
    assert man_bytes is not None

    staging_root = Path(staging_root)
    entry = {
        "track_id": receipt.track_id,
        "audit_verdict": receipt.audit_verdict,
        "vault_clearance": receipt.vault_clearance,
        "public_clearance": receipt.public_clearance,
        "author_family": receipt.author_family,
        "auditor_family": receipt.auditor_family,
        "summary": receipt.summary,
        "metrics": receipt.metrics,
        "files_sha256": {k: verified_files[k][0] for k in sorted(verified_files)},
    }

    manifest_hashes: list[str] = []
    if vault_ok:
        v_dir = staging_root / "private_vault" / receipt.track_id
        _safe_write_staged_tree(v_dir, verified_files, man_bytes)
        v_man = staging_root / "private_vault" / "vault_manifest.json"
        v_data = json.loads(v_man.read_text(encoding="utf-8")) if v_man.is_file() else {"tracks": {}}
        v_data["tracks"][receipt.track_id] = entry
        v_bytes = (json.dumps(v_data, indent=2, sort_keys=True) + "\n").encode("utf-8")
        v_man.write_bytes(v_bytes)
        manifest_hashes.append(hashlib.sha256(v_bytes).hexdigest())

    if public_ok:
        p_dir = staging_root / "public_ledger" / receipt.track_id
        _safe_write_staged_tree(p_dir, verified_files, man_bytes)
        p_man = staging_root / "public_ledger" / "public_ledger_manifest.json"
        p_data = json.loads(p_man.read_text(encoding="utf-8")) if p_man.is_file() else {"tracks": {}}
        p_data["tracks"][receipt.track_id] = entry
        p_bytes = (json.dumps(p_data, indent=2, sort_keys=True) + "\n").encode("utf-8")
        p_man.write_bytes(p_bytes)
        manifest_hashes.append(hashlib.sha256(p_bytes).hexdigest())

    idx_path = staging_root / "ledger_index.json"
    idx_data = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.is_file() else {"entries": {}}
    idx_data["entries"][receipt.track_id] = {
        "audit_verdict": receipt.audit_verdict,
        "push_go_vault": vault_ok,
        "push_go_public": public_ok,
        "file_count": len(verified_files),
    }
    idx_bytes = (json.dumps(idx_data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    idx_path.write_bytes(idx_bytes)
    manifest_hashes.append(hashlib.sha256(idx_bytes).hexdigest())

    combined_sha = hashlib.sha256("|".join(manifest_hashes).encode("utf-8")).hexdigest()
    lat_ms = (time.perf_counter_ns() - t0) / 1e6
    return StageResult(
        track_id=receipt.track_id,
        push_go=True,
        push_go_vault=vault_ok,
        push_go_public=public_ok,
        blocking_reasons=(),
        verified_file_count=len(verified_files),
        staged_manifest_sha256=combined_sha,
        llm_tokens_used=0,
        elapsed_ms=round(lat_ms, 5),
    )


def project_gate10_board_flag(result: StageResult) -> dict[str, Any]:
    """Project single binary PUSH_GO flag and blockers onto the flat transparent owner board."""
    return {
        "track_id": result.track_id,
        "push_go": result.push_go,
        "push_go_vault": result.push_go_vault,
        "push_go_public": result.push_go_public,
        "blocking_reasons": list(result.blocking_reasons),
        "staged_manifest_sha256": result.staged_manifest_sha256,
        "llm_tokens_used": result.llm_tokens_used,
        "elapsed_ms": result.elapsed_ms,
    }
