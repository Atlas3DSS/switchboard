#!/usr/bin/env python3
"""Standalone pure-stdlib isolated executor for Switchboard Local Checks (`sb_local_checks_v1`).

Invoked by hub-dispatched `devbox_cpu` Switchboard jobs as:
  python3 -IB /path/to/local_check_exec.py --stdin-file IN --result-file OUT --script-relpath REL --max-wall-s N

Security & determinism invariants:
- Zero imports outside Python standard library (safe under `-IB` from immutable releases).
- Re-verifies no-symlink regular file strictly inside `project_root` AND exact `entry_sha256` at execve time.
- Executes ONLY `["/usr/bin/python3", "-IB", abs_script]` (zero extra CLI args, `shell=False`), wrapped in
  `unshare -rn` for kernel network-namespace isolation when user namespaces are permitted.
- Stripped minimal environment (zero API keys, tokens, proxies, or Switchboard env vars) + private empty HOME/TMPDIR.
- Hard caps: stdin <= 65536 B, stdout <= 65536 B, stderr <= 8192 B, wall-time timeout, RLIMIT_CPU/FSIZE/NOFILE.
- Validates stdout strictly against `sb_local_check_stdout_v1` JSON schema; any breach fails closed with exit 125.
"""
import argparse
import hashlib
import json
import os
import resource
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

STDIN_SCHEMA = "sb_local_check_stdin_v1"
STDOUT_SCHEMA = "sb_local_check_stdout_v1"
MAX_SCRIPT_BYTES = 512 * 1024
MAX_STDIN_BYTES = 65536
MAX_STDOUT_BYTES = 65536
MAX_STDERR_BYTES = 8192
MAX_SUMMARY_CHARS = 500
MAX_METRICS_BYTES = 8192
MAX_FINDINGS_COUNT = 32
MAX_FINDINGS_BYTES = 8192
MAX_COMPACT_RESULT_BYTES = 16384
ALLOWED_RESULT_STATUSES = frozenset({"ok", "warn", "fail", "unknown"})
ALLOWED_FINDING_SEVERITIES = frozenset({"info", "warn", "fail"})


def _canon(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _write_result_atomic(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, sort_keys=True, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _verify_pinned_script(project_root, relpath, expected_sha256):
    root_real = os.path.realpath(project_root)
    if not root_real or root_real == "/" or not os.path.isdir(root_real):
        return None, "invalid_project_root"
    if not relpath or not isinstance(relpath, str) or "\x00" in relpath:
        return None, "invalid_script_relpath"
    if relpath.startswith("/") or "\\" in relpath:
        return None, "script_must_be_relative_posix"
    parts = relpath.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None, "script_traversal_rejected"
    cur = root_real
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return None, "script_symlink_rejected"
    try:
        st = os.lstat(cur)
    except OSError:
        return None, "script_not_found"
    if not stat.S_ISREG(st.st_mode):
        return None, "script_not_regular_file"
    if st.st_size < 1 or st.st_size > MAX_SCRIPT_BYTES:
        return None, f"script_size_out_of_bounds({st.st_size})"
    real_cur = os.path.realpath(cur)
    if not (real_cur == cur and real_cur.startswith(root_real + os.sep)):
        return None, "script_outside_project_root"
    try:
        with open(cur, "rb") as f:
            raw = f.read(MAX_SCRIPT_BYTES + 1)
    except OSError as e:
        return None, f"script_read_error({e})"
    if len(raw) > MAX_SCRIPT_BYTES:
        return None, "script_size_out_of_bounds"
    actual = _sha256_bytes(raw)
    if actual != str(expected_sha256 or "").strip().lower():
        return None, f"pin_mismatch_at_execve(expected={str(expected_sha256)[:12]},actual={actual[:12]})"
    return cur, ""


def _can_unshare_net(py_bin):
    unshare = shutil.which("unshare")
    if not unshare:
        return None
    try:
        r = subprocess.run(
            [unshare, "-rn", py_bin, "-IB", "-c", "pass"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
        return unshare if r.returncode == 0 else None
    except Exception:
        return None


def _validate_stdout_json(raw_stdout, expected_input_hash):
    try:
        text = raw_stdout.decode("utf-8")
        obj = json.loads(text)
    except (UnicodeDecodeError, ValueError) as e:
        return None, f"invalid_stdout_json({e})"
    if not isinstance(obj, dict):
        return None, "stdout_json_not_object"
    if obj.get("schema") != STDOUT_SCHEMA:
        return None, f"invalid_stdout_schema({obj.get('schema')!r})"
    st = str(obj.get("status") or "").strip().lower()
    if st not in ALLOWED_RESULT_STATUSES:
        return None, f"invalid_result_status({st!r})"
    summary = obj.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None, "missing_or_invalid_summary"
    summary = summary.strip().replace("\r", " ").replace("\n", " ")
    if len(summary) > MAX_SUMMARY_CHARS:
        return None, f"summary_too_long({len(summary)}>{MAX_SUMMARY_CHARS})"

    metrics = obj.get("metrics")
    if metrics is None:
        metrics = {}
    if not isinstance(metrics, dict):
        return None, "metrics_must_be_object"
    if len(_canon(metrics).encode("utf-8")) > MAX_METRICS_BYTES:
        return None, "metrics_bytes_cap_exceeded"

    findings = obj.get("findings")
    if findings is None:
        findings = []
    if not isinstance(findings, list) or len(findings) > MAX_FINDINGS_COUNT:
        return None, "findings_invalid_or_count_exceeded"
    clean_findings = []
    for i, item in enumerate(findings):
        if not isinstance(item, dict):
            return None, f"finding_{i}_not_object"
        code = str(item.get("code") or "").strip()[:80]
        sev = str(item.get("severity") or "info").strip().lower()
        detail = str(item.get("detail") or "").strip()[:240]
        if not code:
            return None, f"finding_{i}_missing_code"
        if sev not in ALLOWED_FINDING_SEVERITIES:
            return None, f"finding_{i}_invalid_severity({sev!r})"
        clean_findings.append({"code": code, "severity": sev, "detail": detail})
    if len(_canon(clean_findings).encode("utf-8")) > MAX_FINDINGS_BYTES:
        return None, "findings_bytes_cap_exceeded"

    echo = obj.get("input_hash_echo")
    if echo is not None:
        if not isinstance(echo, str) or echo.strip().lower() != str(expected_input_hash or "").strip().lower():
            return None, "input_hash_echo_mismatch"

    compact = {
        "schema": STDOUT_SCHEMA,
        "status": st,
        "summary": summary,
        "metrics": metrics,
        "findings": clean_findings,
    }
    if len(_canon(compact).encode("utf-8")) > MAX_COMPACT_RESULT_BYTES:
        return None, "compact_result_bytes_cap_exceeded"
    return compact, ""


def execute_isolated(stdin_bytes, project_root, script_relpath, expected_sha256, max_wall_s, expected_input_hash):
    """Run one pinned Python verifier under strict isolation, byte caps, and wall-time limits."""
    if len(stdin_bytes) > MAX_STDIN_BYTES:
        return {
            "ok": False, "run_status": "io_cap_exceeded", "exit_code": 125,
            "error": f"stdin_bytes_exceeded({len(stdin_bytes)}>{MAX_STDIN_BYTES})", "net_isolated": False,
        }
    script_abs, err = _verify_pinned_script(project_root, script_relpath, expected_sha256)
    if err:
        return {
            "ok": False, "run_status": "pin_mismatch", "exit_code": 125,
            "error": err, "net_isolated": False,
        }

    py_bin = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    unshare = _can_unshare_net(py_bin)
    argv = ([unshare, "-rn", py_bin, "-IB", script_abs] if unshare else [py_bin, "-IB", script_abs])
    net_isolated = bool(unshare)
    wall = max(1, min(int(max_wall_s or 120), 900))

    with tempfile.TemporaryDirectory(prefix="sb-lchk-home-") as tmp_home:
        os.chmod(tmp_home, 0o700)
        clean_env = {
            "LC_ALL": "C.UTF-8",
            "LANG": "C.UTF-8",
            "PATH": "/usr/bin:/bin",
            "HOME": tmp_home,
            "TMPDIR": tmp_home,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "SB_LOCAL_CHECK_ISOLATED": "1",
        }

        def _preexec():
            os.setsid()
            try:
                resource.setrlimit(resource.RLIMIT_CPU, (wall + 5, wall + 10))
            except (OSError, ValueError):
                pass
            try:
                resource.setrlimit(resource.RLIMIT_FSIZE, (4 * 1024 * 1024, 4 * 1024 * 1024))
            except (OSError, ValueError):
                pass
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
            except (OSError, ValueError):
                pass

        t0 = time.monotonic()
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=os.path.realpath(project_root),
            env=clean_env,
            shell=False,
            close_fds=True,
            preexec_fn=_preexec,
        )

        def _kill_group():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        out_buf = bytearray()
        err_buf = bytearray()
        in_view = memoryview(stdin_bytes)
        in_off = 0
        io_breach = ""
        timed_out = False

        for fd_obj in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(fd_obj.fileno(), False)

        sel = selectors.DefaultSelector()
        try:
            if in_off < len(in_view):
                sel.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()
            sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
            sel.register(proc.stderr, selectors.EVENT_READ, "stderr")

            while sel.get_map():
                rem = (t0 + wall) - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    _kill_group()
                    break
                events = sel.select(timeout=min(0.25, rem))
                for key, _mask in events:
                    tag = key.data
                    fobj = key.fileobj
                    if tag == "stdin":
                        try:
                            n = os.write(fobj.fileno(), in_view[in_off:in_off + 8192])
                            in_off += n
                            if in_off >= len(in_view):
                                sel.unregister(fobj)
                                fobj.close()
                        except (BrokenPipeError, OSError):
                            sel.unregister(fobj)
                            try:
                                fobj.close()
                            except OSError:
                                pass
                    elif tag == "stdout":
                        chunk = os.read(fobj.fileno(), 8192)
                        if not chunk:
                            sel.unregister(fobj)
                            fobj.close()
                        else:
                            out_buf.extend(chunk)
                            if len(out_buf) > MAX_STDOUT_BYTES:
                                io_breach = f"stdout_cap_exceeded(>{MAX_STDOUT_BYTES})"
                                _kill_group()
                                break
                    elif tag == "stderr":
                        chunk = os.read(fobj.fileno(), 4096)
                        if not chunk:
                            sel.unregister(fobj)
                            fobj.close()
                        else:
                            err_buf.extend(chunk)
                            if len(err_buf) > MAX_STDERR_BYTES:
                                io_breach = f"stderr_cap_exceeded(>{MAX_STDERR_BYTES})"
                                _kill_group()
                                break
                if io_breach or timed_out:
                    break
        finally:
            sel.close()
            for fobj in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if not fobj.closed:
                        fobj.close()
                except Exception:
                    pass
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_group()
                rc = proc.wait(timeout=5)

    elapsed_s = round(time.monotonic() - t0, 3)
    stderr_tail = err_buf.decode("utf-8", errors="replace").strip()[-1024:]
    if timed_out:
        return {
            "ok": False, "run_status": "timeout", "exit_code": 124, "elapsed_s": elapsed_s,
            "error": f"wall_timeout_exceeded({wall}s)", "stderr_tail": stderr_tail, "net_isolated": net_isolated,
        }
    if io_breach:
        return {
            "ok": False, "run_status": "io_cap_exceeded", "exit_code": 125, "elapsed_s": elapsed_s,
            "error": io_breach, "stderr_tail": stderr_tail, "net_isolated": net_isolated,
        }
    if rc != 0:
        return {
            "ok": False, "run_status": "failed", "exit_code": int(rc), "elapsed_s": elapsed_s,
            "error": stderr_tail or f"nonzero_exit({rc})", "stderr_tail": stderr_tail, "net_isolated": net_isolated,
        }
    compact, v_err = _validate_stdout_json(bytes(out_buf), expected_input_hash)
    if v_err:
        return {
            "ok": False, "run_status": "invalid_output", "exit_code": 125, "elapsed_s": elapsed_s,
            "error": v_err, "stderr_tail": stderr_tail, "net_isolated": net_isolated,
        }
    return {
        "ok": True,
        "run_status": "completed",
        "exit_code": 0,
        "elapsed_s": elapsed_s,
        "result": compact,
        "result_hash": _sha256_bytes(_canon(compact).encode("utf-8")),
        "stderr_tail": stderr_tail[:256],
        "net_isolated": net_isolated,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Isolated executor for Switchboard local checks")
    ap.add_argument("--stdin-file", required=True)
    ap.add_argument("--result-file", required=True)
    ap.add_argument("--script-relpath", required=True)
    ap.add_argument("--max-wall-s", type=int, default=120)
    args = ap.parse_args(argv)
    try:
        with open(args.stdin_file, "rb") as f:
            raw_stdin = f.read(MAX_STDIN_BYTES + 1)
        payload = json.loads(raw_stdin.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("schema") != STDIN_SCHEMA:
            res = {"ok": False, "run_status": "invalid_output", "exit_code": 125, "error": "invalid_stdin_payload"}
        else:
            res = execute_isolated(
                raw_stdin,
                payload.get("project_root") or "",
                args.script_relpath,
                payload.get("entry_sha256") or "",
                args.max_wall_s,
                payload.get("input_hash") or "",
            )
    except Exception as e:
        res = {"ok": False, "run_status": "failed", "exit_code": 125, "error": f"wrapper_error({type(e).__name__}: {e})"}
    _write_result_atomic(args.result_file, res)
    return int(res.get("exit_code") if res.get("exit_code") is not None else 1)


if __name__ == "__main__":
    sys.exit(main())
