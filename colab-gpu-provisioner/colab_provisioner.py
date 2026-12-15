"""Infinite retry provisioner for Google Colab GPU runtimes via official google-colab-cli.

Rules:
- Rotates through requested GPUs (default: G4, H100).
- Each provisioning attempt gets a random timeout between --min-timeout (120s)
  and --max-timeout (180s). Exceeding the timeout kills/cancels the attempt.
- Sets COLAB_CLI_ASSIGN_RETRIES=0 so the CLI does not silently multiply timeouts.
- Reconciles against `colab sessions` before every attempt and right after every
  timeout/exit to prevent leaking duplicate VMs and burning compute units.
- Stops cleanly on success, user STOP file, auth failure, entitlement rejection
  for all target GPUs, or CAPTCHA/verification blocks (never attempts bypass).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_STATE_DIR = Path(__file__).resolve().parent / "state"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
DEFAULT_COLAB_EXE = Path.home() / ".local" / "bin" / ("colab.exe" if os.name == "nt" else "colab")

SESSION_LINE_RE = re.compile(
    r"^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s+\|\s+"
    r"Hardware:\s+(?P<hardware>[^|]+?)\s+\|\s+"
    r"Shape:\s+(?P<shape>[^|]+?)\s+\|\s+"
    r"Variant:\s+(?P<variant>[^|]+?)"
    r"(?:\s+\|\s+Status:\s+(?P<status>.+?))?\s*$"
)

AUTH_BLOCK_RE = re.compile(
    r"(?:http\s*(?:error\s*)?401\b|httperror:\s*401\b|"
    r"\b401\s+(?:client\s+error|unauthorized)\b|\berror\s+401\b|"
    r"invalid_grant|refresherror|enter the authorization code|eoferror|"
    r"no valid default credentials|unauthorized_client|"
    r"token has been expired or revoked)",
    re.IGNORECASE,
)

COLAB_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:,\d+)?\s+-")
COLAB_LOG_401_RE = re.compile(
    r"(?:Response:\s*401\s+Unauthorized|Error\s+401\s*\(Unauthorized\)|"
    r'HTTP/1\.[01]"\s+401\b|invalid_grant|unauthorized_client)',
    re.IGNORECASE,
)
COLAB_LOG_200_RE = re.compile(r"Response:\s*200\s+OK", re.IGNORECASE)

VERIFY_BLOCK_RE = re.compile(
    r"(?:recaptcha|hcaptcha|captcha|verify you are human|"
    r"account.{0,20}suspended|abuse.{0,20}detected|automated.{0,20}queries)",
    re.IGNORECASE,
)

ENTITLEMENT_BLOCK_RE = re.compile(
    r"(?:backend rejected accelerator|not have quota or entitlement)",
    re.IGNORECASE,
)

BALANCE_BLOCK_RE = re.compile(
    r"(?:insufficient compute units|out of compute units|no compute units remaining)",
    re.IGNORECASE,
)

_stop_requested = False


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _handle_signal(signum: int, _frame: Any) -> None:
    global _stop_requested
    _stop_requested = True


def _find_colab_exe(explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    found = shutil.which("colab")
    if found:
        return found
    sibling = Path(sys.executable).resolve().parent / ("colab.exe" if os.name == "nt" else "colab")
    if sibling.exists():
        return str(sibling)
    if DEFAULT_COLAB_EXE.exists():
        return str(DEFAULT_COLAB_EXE)
    raise FileNotFoundError(
        "Could not locate `colab` CLI executable. Install via: uv tool install google-colab-cli"
    )


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_log(log_path: Path, message: str) -> None:
    line = f"[{_now_iso()}] {message}"
    print(line, flush=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _append_jsonl(jsonl_path: Path, record: dict[str, Any]) -> None:
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _no_window_kwargs() -> dict[str, Any]:
    """Hide all console windows on Windows (prevents stray CMD popups from colab.exe/taskkill)."""
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        return {
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
            "startupinfo": si,
        }
    return {}


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            **_no_window_kwargs(),
        )
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _base_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    # Prevent Typer/Rich from emitting giant 10KB traceback boxes that fill the 4KB Windows pipe buffer.
    env["_TYPER_STANDARD_TRACEBACK"] = "1"
    env["RICH_DISABLE"] = "1"
    if extra:
        env.update(extra)
    return env


def _resolve_colab_cli_log_path(log_path_override: Optional[Path] = None) -> Path:
    if log_path_override is not None:
        return Path(log_path_override)
    home = (os.environ.get("USERPROFILE") or os.environ.get("HOME") or "").strip()
    base = Path(home) if home else Path.home()
    return base / ".config" / "colab-cli" / "colab.log"


def _colab_log_recent_401(since_ts: float, log_path_override: Optional[Path] = None) -> str:
    """Inspect the isolated profile's colab-cli debug log for recent HTTP 401 Unauthorized responses.
    Returns a concise diagnostic string if a 401 occurred after `since_ts` without a later 200 OK."""
    log_p = _resolve_colab_cli_log_path(log_path_override)
    try:
        st = log_p.stat()
    except OSError:
        return ""
    if st.st_mtime < (since_ts - 2.0):
        return ""
    try:
        with log_p.open("rb") as fh:
            size = st.st_size
            if size > 24576:
                fh.seek(size - 24576)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""

    cur_ts: Optional[float] = None
    saw_ts = False
    last_401_ts = -1.0
    last_401_line = ""
    last_200_ts = -1.0
    cutoff = since_ts - 3.0

    for raw_line in tail.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = COLAB_LOG_TS_RE.match(line)
        if m:
            saw_ts = True
            try:
                cur_ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                pass
        in_window = (cur_ts >= cutoff) if cur_ts is not None else (not saw_ts)
        if not in_window:
            continue
        if COLAB_LOG_401_RE.search(line):
            last_401_ts = cur_ts if cur_ts is not None else st.st_mtime
            last_401_line = line[:180]
        elif COLAB_LOG_200_RE.search(line):
            last_200_ts = cur_ts if cur_ts is not None else st.st_mtime

    if last_401_ts >= 0.0 and last_401_ts >= last_200_ts:
        return f"Colab backend HTTP 401 Unauthorized (colab.log: {last_401_line})"
    return ""


def _start_pipe_drainer(stream: Any, max_chars: int = 65536) -> tuple[list[str], threading.Thread]:
    """Continuously drain a child process stdout pipe in a background thread so large tracebacks
    never deadlock on the 4KB Windows pipe buffer, retaining both head and tail if oversized."""
    buf: list[str] = []

    def _reader() -> None:
        total = 0
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                buf.append(chunk)
                total += len(chunk)
                if total > max_chars * 2:
                    joined = "".join(buf)
                    half = max_chars // 2
                    kept = joined[:half] + "\n...[truncated]...\n" + joined[-half:]
                    buf[:] = [kept]
                    total = len(kept)
        except Exception:
            pass

    t = threading.Thread(target=_reader, name="colab-stdout-drain", daemon=True)
    t.start()
    return buf, t


def _load_json_config(path: Optional[Path]) -> dict[str, Any]:
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _format_gpu_rounds(gpus_str: str, gpu_rounds: Any) -> str:
    if not isinstance(gpu_rounds, dict) or not gpu_rounds:
        return gpus_str
    base = [g.strip().upper() for g in str(gpus_str).split(",") if g.strip()]
    for k in gpu_rounds:
        ku = str(k).strip().upper()
        if ku and ku not in base:
            base.append(ku)
    parts: list[str] = []
    for g in base:
        raw_cnt = gpu_rounds.get(g, gpu_rounds.get(g.lower(), 1))
        try:
            cnt = int(raw_cnt)
        except (TypeError, ValueError):
            cnt = 1
        if cnt <= 0:
            continue
        parts.append(f"{g}:{cnt}" if cnt > 1 else g)
    return ",".join(parts) if parts else gpus_str


def _parse_gpu_schedule(gpus_spec: str) -> tuple[list[str], list[str]]:
    """Parse 'G4:2,H100:1' or 'G4,G4,H100' into (schedule_list, unique_list)."""
    schedule: list[str] = []
    unique: list[str] = []
    for raw in gpus_spec.split(","):
        token = raw.strip()
        if not token:
            continue
        if ":" in token:
            gpu_part, count_part = token.split(":", 1)
            gpu = gpu_part.strip().upper()
            try:
                count = int(count_part.strip())
            except ValueError as exc:
                raise ValueError(f"Invalid GPU repeat count in '{token}'") from exc
            if count < 1:
                raise ValueError(f"GPU repeat count must be >= 1 in '{token}'")
        else:
            gpu = token.upper()
            count = 1
        if not gpu:
            continue
        if gpu not in unique:
            unique.append(gpu)
        schedule.extend([gpu] * count)
    return schedule, unique


def _run_quick_colab(
    colab_exe: str,
    auth: str,
    args: list[str],
    timeout_s: float = 35.0,
    stdin_text: Optional[str] = None,
) -> tuple[int, str]:
    cmd = [colab_exe, "--no-public-api", "--auth", auth, *args]
    try:
        res = subprocess.run(
            cmd,
            input=stdin_text,
            stdin=None if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=_base_env({"COLAB_CLI_REQUEST_TIMEOUT": str(int(timeout_s))}),
            **_no_window_kwargs(),
        )
        return res.returncode, (res.stdout or "").strip()
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return 124, f"Timed out after {timeout_s}s. {out}".strip()


def parse_sessions_output(output: str) -> list[dict[str, str]]:
    sessions: list[dict[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        m = SESSION_LINE_RE.match(line)
        if m:
            sessions.append({k: (v or "").strip() for k, v in m.groupdict().items()})
    return sessions


def adopt_orphan_session(endpoint: str, preferred_name: str, auth: str) -> Optional[str]:
    """Adopt a server-side assignment missing from local sessions.json (shown as `[?]`)."""
    try:
        from colab_cli.auth import AuthProvider
        from colab_cli.common import State
        from colab_cli.state import SessionState

        st = State()
        st.auth_provider = AuthProvider(auth)
        st.use_public_api = False
        assignments = st.client.list_assignments()
        for a in assignments:
            if a.endpoint == endpoint:
                info = a.runtime_proxy_info
                session_state = SessionState(
                    name=preferred_name,
                    token=info.token,
                    url=info.url,
                    endpoint=a.endpoint,
                    token_expires_at=info.expires_at(),
                    variant=a.variant.name,
                    accelerator=a.accelerator.value,
                    machine_shape=a.machine_shape.name,
                )
                st.store.add(session_state)
                return preferred_name
    except Exception:
        return None
    return None


def check_target_session(
    colab_exe: str,
    auth: str,
    target_gpus: set[str],
    session_prefix: str,
) -> tuple[Optional[dict[str, str]], list[dict[str, str]], Optional[str], str]:
    """Return (matched_session, all_sessions, block_reason, raw_output)."""
    check_ts = time.time()
    rc, out = _run_quick_colab(colab_exe, auth, ["sessions"], timeout_s=35.0)
    if AUTH_BLOCK_RE.search(out):
        return None, [], "blocked_auth", out
    if VERIFY_BLOCK_RE.search(out):
        return None, [], "blocked_verification", out
    if rc != 0:
        log_401 = _colab_log_recent_401(check_ts)
        if log_401:
            combined = f"{out} | {log_401}".strip(" |")
            return None, [], "blocked_auth", combined
        return None, [], None, out

    all_sessions = parse_sessions_output(out)
    for sess in all_sessions:
        hw = sess["hardware"].upper()
        if hw in target_gpus:
            if sess["name"] == "?":
                desired = f"{session_prefix}-{hw.lower()}"
                adopted = adopt_orphan_session(sess["endpoint"], desired, auth)
                if adopted:
                    sess["name"] = adopted
                    sess["adopted_from_orphan"] = "true"
            return sess, all_sessions, None, out
    return None, all_sessions, None, out


def collect_success_details(
    colab_exe: str,
    auth: str,
    sess: dict[str, str],
) -> dict[str, Any]:
    name = sess["name"]
    browser_url = ""
    if name and name != "?":
        rc_u, out_u = _run_quick_colab(colab_exe, auth, ["url", "-s", name], timeout_s=20.0)
        if rc_u == 0:
            browser_url = out_u.splitlines()[-1].strip() if out_u else ""
    else:
        ep = sess["endpoint"]
        browser_url = (
            f"https://colab.research.google.com/notebooks/empty.ipynb"
            f"#datalabBackendUrl=https://colab.research.google.com/tun/m/{ep}"
        )

    _, usage_out = _run_quick_colab(colab_exe, auth, ["usage"], timeout_s=20.0)

    gpu_probe = ""
    content_ls = ""
    if name and name != "?":
        rc_g, out_g = _run_quick_colab(
            colab_exe,
            auth,
            ["exec", "-s", name],
            timeout_s=45.0,
            stdin_text="!nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader\n",
        )
        if rc_g == 0:
            gpu_probe = out_g
        rc_l, out_l = _run_quick_colab(
            colab_exe,
            auth,
            ["exec", "-s", name],
            timeout_s=30.0,
            stdin_text="!ls -la /content\n",
        )
        if rc_l == 0:
            content_ls = out_l

    return {
        "session": sess,
        "browser_url": browser_url,
        "usage": usage_out,
        "nvidia_smi": gpu_probe,
        "content_ls": content_ls,
    }


def verify_auth_recovered(
    colab_exe: str,
    auth: str,
    log_path: Path,
    stop_file: Path,
    delays: tuple[float, ...] = (5.0, 15.0, 30.0),
) -> tuple[bool, str]:
    """Confirm whether an apparent auth error is transient (e.g. token refresh network blip).

    IMPORTANT: `colab whoami` only calls Google OAuth `/userinfo`, which still succeeds even when
    Colab rejects `/tun/m/*` with HTTP 401 (e.g., token missing `colaboratory` scope or revoked).
    Therefore recovery requires BOTH `colab whoami` AND a real Colab API call (`colab sessions`)
    to succeed without HTTP 401.
    Returns (recovered, last_diagnostic_output).
    """
    last_out = ""
    for idx, wait_s in enumerate(delays, 1):
        if _interruptible_sleep(wait_s, stop_file):
            return False, "Interrupted while re-checking auth"
        rc, out = _run_quick_colab(colab_exe, auth, ["whoami"], timeout_s=35.0)
        last_out = out
        if rc == 0 and "Email:" in out:
            email_line = next((l.strip() for l in out.splitlines() if "Email:" in l), "ok")
            sess_ts = time.time()
            s_rc, s_out = _run_quick_colab(colab_exe, auth, ["sessions"], timeout_s=35.0)
            log_401 = _colab_log_recent_401(sess_ts)
            if s_rc == 0 and not AUTH_BLOCK_RE.search(s_out) and not log_401:
                _append_log(
                    log_path,
                    f"Transient auth refresh blip recovered on check #{idx} ({email_line}, sessions OK); continuing.",
                )
                return True, out
            reason = log_401 or " | ".join(l.strip() for l in s_out.splitlines() if l.strip())[-280:] or f"sessions rc={s_rc}"
            last_out = f"{email_line} | Colab backend unauthorized: {reason}"
            _append_log(
                log_path,
                f"Auth check #{idx}/{len(delays)}: whoami OK ({email_line}) but Colab API rejected (rc={s_rc}): {reason[:260]}",
            )
            continue
        _append_log(
            log_path,
            f"Auth check #{idx}/{len(delays)} failed (rc={rc}): "
            + " | ".join(l.strip() for l in out.splitlines() if l.strip())[-300:],
        )
    return False, last_out


def _count_prior_attempts(jsonl_path: Path) -> int:
    if not jsonl_path.exists():
        return 0
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return 0


def _interruptible_sleep(seconds: float, stop_file: Path) -> bool:
    """Sleep in 0.5s increments. Returns True if interrupted by STOP file or signal."""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if _stop_requested or stop_file.exists():
            return True
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    return _stop_requested or stop_file.exists()


def _acquire_single_instance(pid_path: Path, lock_path: Path) -> Any:
    """Acquire an exclusive OS file lock so only one provisioner runs at once."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if pid_path.exists():
        try:
            old_pid = int(pid_path.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _is_pid_running(old_pid):
                raise RuntimeError(f"Another provisioner instance is already running (PID {old_pid}).")
        except ValueError:
            pass

    fh = lock_path.open("a+b")
    fh.seek(0)
    if os.name == "nt":
        import msvcrt

        try:
            if lock_path.stat().st_size == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            fh.close()
            raise RuntimeError("Another provisioner instance holds the lock.") from exc
    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    return fh


def main() -> int:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", default=str(DEFAULT_CONFIG_PATH) if DEFAULT_CONFIG_PATH.exists() else None)
    pre_args, _ = pre.parse_known_args()
    cfg = _load_json_config(Path(pre_args.config)) if pre_args.config else {}
    prov_cfg = cfg.get("provision") if isinstance(cfg.get("provision"), dict) else {}

    default_gpus = _format_gpu_rounds(
        str(prov_cfg.get("gpus") or "G4,H100"),
        prov_cfg.get("gpu_rounds"),
    )
    default_min_timeout = int(prov_cfg.get("min_timeout", 120))
    default_max_timeout = int(prov_cfg.get("max_timeout", 180))
    default_high_mem = bool(prov_cfg.get("high_mem", False))
    default_auth = str(prov_cfg.get("auth") or "oauth2")
    default_prefix = str(prov_cfg.get("session_prefix") or "auto")
    default_max_attempts = int(prov_cfg.get("max_attempts", 0))

    parser = argparse.ArgumentParser(description="Retry provisioning Google Colab GPU runtimes.")
    parser.add_argument("--config", default=pre_args.config, help="Path to JSON config file")
    parser.add_argument("--gpus", default=default_gpus, help="GPU schedule, e.g. G4:2,H100:1 or G4,H100")
    parser.add_argument("--min-timeout", type=int, default=default_min_timeout, help="Min random timeout seconds (default: 120)")
    parser.add_argument("--max-timeout", type=int, default=default_max_timeout, help="Max random timeout seconds (default: 180)")
    parser.add_argument("--high-mem", action="store_true", default=default_high_mem, help="Pass --high-mem to `colab new`")
    parser.add_argument("--auth", default=default_auth, choices=["oauth2", "adc"], help="Colab CLI auth provider")
    parser.add_argument("--session-prefix", default=default_prefix, help="Session name prefix (default: auto)")
    parser.add_argument("--fail-delay-min", type=float, default=10.0, help="Min delay after fast failure (s)")
    parser.add_argument("--fail-delay-max", type=float, default=20.0, help="Max delay after fast failure (s)")
    parser.add_argument("--timeout-delay-min", type=float, default=2.0, help="Min delay after cancelled timeout (s)")
    parser.add_argument("--timeout-delay-max", type=float, default=5.0, help="Max delay after cancelled timeout (s)")
    parser.add_argument("--max-attempts", type=int, default=default_max_attempts, help="0 = unlimited retries until success")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR), help="Directory for logs/status/lock")
    parser.add_argument("--colab-exe", default=cfg.get("colab_exe"), help="Explicit path to colab executable")
    args = parser.parse_args()

    if args.min_timeout < 10 or args.max_timeout < args.min_timeout:
        parser.error("--min-timeout must be >= 10 and <= --max-timeout")

    try:
        target_gpu_list, unique_gpu_list = _parse_gpu_schedule(args.gpus)
    except ValueError as exc:
        parser.error(str(exc))
    if not target_gpu_list:
        parser.error("--gpus must contain at least one GPU type")
    target_gpu_set = set(unique_gpu_list)

    colab_exe = _find_colab_exe(args.colab_exe)
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "provisioner.log"
    jsonl_path = state_dir / "attempts.jsonl"
    status_path = state_dir / "status.json"
    success_path = state_dir / "success.json"
    pid_path = state_dir / "provisioner.pid"
    lock_path = state_dir / "provisioner.lock"
    stop_file = state_dir / "STOP"

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        lock_fh = _acquire_single_instance(pid_path, lock_path)
    except RuntimeError as exc:
        print(f"[{_now_iso()}] {exc}", flush=True)
        return 3

    started_at = _now_iso()
    rejected_gpus: list[str] = []
    attempt = _count_prior_attempts(jsonl_path)
    run_attempts = 0
    consecutive_timeouts = 0
    gpu_cursor = attempt % len(target_gpu_list)

    def save_status(**updates: Any) -> None:
        payload: dict[str, Any] = {
            "pid": os.getpid(),
            "started_at": started_at,
            "updated_at": _now_iso(),
            "target_gpus": unique_gpu_list,
            "gpu_schedule": target_gpu_list,
            "rejected_gpus": rejected_gpus,
            "high_mem": args.high_mem,
            "timeout_range_s": [args.min_timeout, args.max_timeout],
            "max_attempts": args.max_attempts,
            "attempt": attempt,
            "consecutive_timeouts": consecutive_timeouts,
            "auth": args.auth,
        }
        payload.update(updates)
        _atomic_write_json(status_path, payload)

    def finalize_success(sess: dict[str, str], source: str) -> int:
        _append_log(
            log_path,
            f"SUCCESS ({source}): [{sess['name']}] {sess['endpoint']} | "
            f"Hardware={sess['hardware']} | Shape={sess['shape']}",
        )
        details = collect_success_details(colab_exe, args.auth, sess)
        record = {
            "succeeded_at": _now_iso(),
            "started_at": started_at,
            "attempts": attempt,
            "source": source,
            **details,
        }
        _atomic_write_json(success_path, record)
        save_status(
            state="succeeded",
            last_event=f"Allocated {sess['hardware']} ({source})",
            **details,
        )
        _append_log(log_path, f"Browser URL: {details['browser_url']}")
        if details["nvidia_smi"]:
            _append_log(log_path, f"GPU Probe: {details['nvidia_smi']}")
        return 0

    try:
        _append_log(
            log_path,
            f"Starting Colab GPU provisioner | PID={os.getpid()} | GPUs={target_gpu_list} | "
            f"high_mem={args.high_mem} | timeout={args.min_timeout}-{args.max_timeout}s | "
            f"max_attempts={'unlimited' if args.max_attempts == 0 else args.max_attempts}",
        )

        # Clear stale success.json only if no target session exists on server.
        save_status(state="checking_existing", last_event="Checking existing server sessions")
        matched, existing, block, raw_sess = check_target_session(
            colab_exe, args.auth, target_gpu_set, args.session_prefix
        )
        if block == "blocked_auth":
            recovered, whoami_out = verify_auth_recovered(colab_exe, args.auth, log_path, stop_file)
            if not recovered:
                _append_log(log_path, f"STOPPED (blocked_auth): {raw_sess} || whoami: {whoami_out}")
                save_status(state="blocked_auth", last_event="blocked_auth", last_error=f"{raw_sess} | {whoami_out}")
                return 2
            matched, existing, block, raw_sess = check_target_session(
                colab_exe, args.auth, target_gpu_set, args.session_prefix
            )
        if block:
            _append_log(log_path, f"STOPPED ({block}): {raw_sess}")
            save_status(state=block, last_event=block, last_error=raw_sess)
            return 2
        if matched:
            return finalize_success(matched, "already_active")
        if success_path.exists():
            success_path.unlink()
        if existing:
            _append_log(log_path, f"Note: other active non-target sessions: {existing}")

        while True:
            if _stop_requested or stop_file.exists():
                _append_log(log_path, "Stop requested via signal or STOP file. Exiting cleanly.")
                save_status(state="stopped_by_user", last_event="Stopped by user")
                return 0

            if args.max_attempts > 0 and run_attempts >= args.max_attempts:
                _append_log(log_path, f"Reached max_attempts={args.max_attempts}. Exiting.")
                save_status(state="max_attempts_reached", last_event="Max attempts reached")
                return 1

            active_gpus = [g for g in target_gpu_list if g not in rejected_gpus]
            if not active_gpus:
                msg = f"All target GPUs rejected by backend (HTTP 400 / entitlement): {rejected_gpus}"
                _append_log(log_path, f"STOPPED (blocked_entitlement): {msg}")
                save_status(state="blocked_entitlement", last_event="All GPUs rejected", last_error=msg)
                return 2

            gpu = active_gpus[gpu_cursor % len(active_gpus)]
            gpu_cursor += 1
            attempt += 1
            run_attempts += 1

            timeout_s = random.randint(args.min_timeout, args.max_timeout)
            session_name = f"{args.session_prefix}-{gpu.lower()}"
            attempt_started_iso = _now_iso()
            attempt_wall_ts = time.time()
            t0 = time.monotonic()

            cmd = [
                colab_exe,
                "--no-public-api",
                "--auth",
                args.auth,
                "new",
                "-s",
                session_name,
                "--gpu",
                gpu,
            ]
            if args.high_mem:
                cmd.append("--high-mem")

            _append_log(
                log_path,
                f"Attempt #{attempt}: requesting GPU={gpu} (session={session_name}, timeout={timeout_s}s)...",
            )
            save_status(
                state="provisioning",
                current_gpu=gpu,
                current_timeout_s=timeout_s,
                current_attempt_started_at=attempt_started_iso,
                last_event=f"Attempt #{attempt}: requesting {gpu} (timeout {timeout_s}s)",
            )

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_base_env(
                    {
                        "COLAB_CLI_REQUEST_TIMEOUT": str(timeout_s),
                        "COLAB_CLI_ASSIGN_RETRIES": "0",
                        "COLAB_CLI_RETRY_BACKOFF": "0",
                    }
                ),
                **_no_window_kwargs(),
            )

            out_chunks: list[str] = []
            drain_thread: Optional[threading.Thread] = None
            if proc.stdout is not None:
                out_chunks, drain_thread = _start_pipe_drainer(proc.stdout)

            timed_out = False
            interrupted = False
            while proc.poll() is None:
                elapsed = time.monotonic() - t0
                if _stop_requested or stop_file.exists():
                    interrupted = True
                    _kill_process_tree(proc)
                    break
                if elapsed >= timeout_s:
                    timed_out = True
                    _kill_process_tree(proc)
                    break
                time.sleep(0.5)

            elapsed_s = round(time.monotonic() - t0, 2)
            if drain_thread is not None:
                drain_thread.join(timeout=5.0)
            out = "".join(out_chunks).strip()
            rc = proc.returncode if proc.returncode is not None else -1

            if interrupted:
                _append_log(log_path, f"Attempt #{attempt} cancelled by user stop after {elapsed_s}s.")
                save_status(state="stopped_by_user", last_event=f"Cancelled attempt #{attempt} by user")
                return 0

            # CLI itself may also raise ReadTimeout just under hard timeout.
            if not timed_out and "timed out" in out.lower() and elapsed_s >= max(10, timeout_s - 5):
                timed_out = True

            compact_out = " | ".join(line.strip() for line in out.splitlines() if line.strip())
            if len(compact_out) > 800:
                compact_out = compact_out[:360] + " ... " + compact_out[-420:]

            outcome = "success" if rc == 0 else ("cancelled_timeout" if timed_out else "failed")
            if outcome == "cancelled_timeout":
                consecutive_timeouts += 1
            else:
                consecutive_timeouts = 0
            _append_log(
                log_path,
                f"Attempt #{attempt} [{gpu}] -> {outcome} (rc={rc}, elapsed={elapsed_s}s/{timeout_s}s) | {compact_out}",
            )
            _append_jsonl(
                jsonl_path,
                {
                    "attempt": attempt,
                    "timestamp": _now_iso(),
                    "started_at": attempt_started_iso,
                    "gpu": gpu,
                    "timeout_s": timeout_s,
                    "elapsed_s": elapsed_s,
                    "returncode": rc,
                    "outcome": outcome,
                    "output": compact_out,
                },
            )

            # Reconcile server state after EVERY attempt (success, timeout, or ambiguous error).
            time.sleep(2.0)
            matched, existing, block, raw_sess = check_target_session(
                colab_exe, args.auth, target_gpu_set, args.session_prefix
            )
            if matched:
                src = "allocated" if rc == 0 else f"reconciled_after_{outcome}"
                return finalize_success(matched, src)

            if rc == 0:
                _append_log(
                    log_path,
                    f"Warning: `colab new` exited 0 but `colab sessions` did not list target GPU yet: {raw_sess}",
                )

            log_401 = _colab_log_recent_401(attempt_wall_ts) if (rc != 0 or timed_out) else ""
            if block == "blocked_auth" or (block is None and (AUTH_BLOCK_RE.search(out) or bool(log_401))):
                auth_detail = raw_sess if block == "blocked_auth" else (log_401 or compact_out)
                compact_detail = " | ".join(l.strip() for l in auth_detail.splitlines() if l.strip())[-500:]
                _append_log(
                    log_path,
                    f"Possible auth/401 error after Attempt #{attempt}: {compact_detail}",
                )
                recovered, whoami_out = verify_auth_recovered(
                    colab_exe, args.auth, log_path, stop_file
                )
                if not recovered:
                    _append_log(log_path, f"STOPPED (blocked_auth): {compact_detail} || verify: {whoami_out[:300]}")
                    save_status(
                        state="blocked_auth",
                        last_outcome=outcome,
                        last_event=f"Attempt #{attempt}: blocked_auth (HTTP 401/鉴权失效，已自动停止抢占)",
                        last_error=f"{compact_detail} || {whoami_out[:300]}",
                    )
                    return 2
                # Re-check server sessions once auth recovered before moving on.
                matched, existing, block, raw_sess = check_target_session(
                    colab_exe, args.auth, target_gpu_set, args.session_prefix
                )
                if matched:
                    return finalize_success(matched, f"reconciled_after_auth_recovery")

            if block and block != "blocked_auth":
                compact_sess = " | ".join(l.strip() for l in raw_sess.splitlines() if l.strip())[:500]
                _append_log(log_path, f"STOPPED ({block}): {compact_sess}")
                save_status(
                    state=block,
                    last_event=f"Attempt #{attempt}: {block}",
                    last_error=compact_sess,
                )
                return 2

            if VERIFY_BLOCK_RE.search(out):
                _append_log(log_path, f"STOPPED (blocked_verification): {compact_out}")
                save_status(
                    state="blocked_verification",
                    last_event=f"Attempt #{attempt}: verification/CAPTCHA gate encountered",
                    last_error=compact_out,
                )
                return 2

            if BALANCE_BLOCK_RE.search(out):
                _append_log(log_path, f"STOPPED (blocked_balance): {compact_out}")
                save_status(
                    state="blocked_balance",
                    last_event=f"Attempt #{attempt}: insufficient compute units",
                    last_error=compact_out,
                )
                return 2

            if ENTITLEMENT_BLOCK_RE.search(out):
                if gpu not in rejected_gpus:
                    rejected_gpus.append(gpu)
                _append_log(
                    log_path,
                    f"GPU {gpu} rejected by backend entitlement check; removed from rotation. "
                    f"Remaining: {[g for g in target_gpu_list if g not in rejected_gpus]}",
                )
                save_status(
                    state="waiting_retry",
                    last_event=f"GPU {gpu} rejected; continuing remaining GPUs",
                    last_error=compact_out,
                )
                continue

            delay_s = (
                random.uniform(args.timeout_delay_min, args.timeout_delay_max)
                if timed_out
                else random.uniform(args.fail_delay_min, args.fail_delay_max)
            )
            delay_s = round(delay_s, 1)
            _append_log(log_path, f"Next retry in {delay_s}s...")
            save_status(
                state="waiting_retry",
                last_gpu=gpu,
                last_outcome=outcome,
                last_elapsed_s=elapsed_s,
                last_timeout_s=timeout_s,
                last_error="" if outcome == "cancelled_timeout" else compact_out,
                next_retry_delay_s=delay_s,
                last_event=f"Attempt #{attempt} [{gpu}] {outcome} ({elapsed_s}s/{timeout_s}s); retrying in {delay_s}s",
            )
            if _interruptible_sleep(delay_s, stop_file):
                _append_log(log_path, "Stop requested during retry cooldown. Exiting cleanly.")
                save_status(state="stopped_by_user", last_event="Stopped by user")
                return 0
    finally:
        try:
            if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
        try:
            lock_fh.close()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
