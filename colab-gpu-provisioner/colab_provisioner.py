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
import base64
import ctypes
import http.client
import json
import os
import random
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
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

HARD_AUTH_BLOCK_RE = re.compile(
    r"(?:http\s*(?:error\s*)?401\b|httperror:\s*401\b|"
    r"\b401\s+(?:client\s+error|unauthorized)\b|\berror\s+401\b|"
    r"invalid_grant|unauthorized_client|"
    r"token has been expired or revoked)",
    re.IGNORECASE,
)

AUTH_BLOCK_RE = re.compile(
    r"(?:http\s*(?:error\s*)?401\b|httperror:\s*401\b|"
    r"\b401\s+(?:client\s+error|unauthorized)\b|\berror\s+401\b|"
    r"invalid_grant|refresherror|enter the authorization code|eoferror|"
    r"no valid default credentials|unauthorized_client|"
    r"token has been expired or revoked)",
    re.IGNORECASE,
)

NETWORK_ERR_RE = re.compile(
    r"(?:connectionreseterror|connectionabortederror|connectionrefusederror|"
    r"connecttimeouterror|readtimeouterror|newconnectionerror|timeouterror|"
    r"ssleoferror|sslerror|proxyerror|maxretryerror|max\s+retries\s+exceeded|"
    r"nameresolutionerror|temporary\s+failure\s+in\s+name\s+resolution|"
    r"getaddrinfo\s+failed|connection\s+aborted|remotedisconnected|urlopen\s+error|"
    r"brokenpipeerror|eof\s+occurred\s+in\s+violation\s+of\s+protocol|"
    r"winerror\s+100(?:5[0-4]|6[01])|timed\s+out\s+after|read\s+timed\s+out|"
    r"connection\s+timed\s+out|failed\s+to\s+establish\s+a\s+new\s+connection)",
    re.IGNORECASE,
)

COLAB_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:,\d+)?\s+-")
COLAB_LOG_401_RE = re.compile(
    r"(?:Response:\s*401\s+Unauthorized|Error\s+401\s*\(Unauthorized\)|"
    r'HTTP/1\.[01]"\s+401\b|invalid_grant|unauthorized_client|'
    r"token\s+has\s+been\s+expired\s+or\s+revoked)",
    re.IGNORECASE,
)
COLAB_LOG_200_RE = re.compile(r"(?:Response:\s*200\s+OK|\"POST /token HTTP/1\.[01]\"\s+200\b)", re.IGNORECASE)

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

CAPACITY_503_RE = re.compile(
    r"(?:backend\s+returned\s+http\s+50[234]\b|\bhttp\s*50[234]\b|"
    r"503\s+service\s+unavailable|capacity\s+for\s+this\s+runtime)",
    re.IGNORECASE,
)

PRECONDITION_412_RE = re.compile(
    r"(?:allocation\s+refused\s*\(precondition\s+failed\)|too\s+many\s+active\s+sessions|"
    r"\bhttp\s*412\b|\b412\s+precondition\s+failed\b)",
    re.IGNORECASE,
)

CLI_EXEC_ERR_RE = re.compile(r"^OSError launching colab CLI\b", re.IGNORECASE)

HIGH_MEM_ONLY_GPUS = frozenset({"L4", "V5E1", "V6E1"})

_stop_requested = False


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _handle_signal(signum: int, _frame: Any) -> None:
    global _stop_requested
    _stop_requested = True


def _normalize_colab_exe_candidate(raw: Optional[str]) -> Optional[str]:
    """Validate & normalize a `colab` CLI executable path (never returns a directory or missing path)."""
    s = str(raw or "").strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if not s:
        return None
    p = Path(s).expanduser()
    if p.is_dir():
        sub_cands = (
            [p / "colab.exe", p / "Scripts" / "colab.exe", p / "bin" / "colab.exe"]
            if os.name == "nt"
            else [p / "colab", p / "bin" / "colab"]
        )
        for cand in sub_cands:
            if cand.is_file():
                return str(cand)
        return None
    if p.is_file():
        if os.name == "nt" and not p.suffix:
            exe_cand = p.with_suffix(".exe")
            if exe_cand.is_file():
                return str(exe_cand)
        return str(p)
    if os.name == "nt" and not p.suffix:
        exe_cand = p.with_suffix(".exe")
        if exe_cand.is_file():
            return str(exe_cand)
    if "/" not in s and "\\" not in s:
        found = shutil.which(s)
        if found:
            fp = Path(found)
            if os.name == "nt" and not fp.suffix and fp.with_suffix(".exe").is_file():
                return str(fp.with_suffix(".exe"))
            if fp.is_file():
                return str(fp)
    return None


def _find_colab_exe(explicit: Optional[str]) -> str:
    if explicit:
        norm = _normalize_colab_exe_candidate(explicit)
        if norm:
            return norm
    found = _normalize_colab_exe_candidate(shutil.which("colab"))
    if found:
        return found
    sibling = Path(sys.executable).resolve().parent / ("colab.exe" if os.name == "nt" else "colab")
    if sibling.is_file():
        return str(sibling)
    cands = [DEFAULT_COLAB_EXE]
    if os.name == "nt":
        uv_dir = (os.environ.get("UV_TOOL_DIR") or "").strip()
        if uv_dir:
            cands.append(Path(uv_dir).expanduser() / "google-colab-cli" / "Scripts" / "colab.exe")
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            base = (os.environ.get(env_key) or "").strip()
            if base:
                cands.append(Path(base) / "uv" / "tools" / "google-colab-cli" / "Scripts" / "colab.exe")
        cands.append(Path.home() / "pipx" / "venvs" / "google-colab-cli" / "Scripts" / "colab.exe")
    else:
        cands.extend([
            Path("/opt/homebrew/bin/colab"),
            Path("/usr/local/bin/colab"),
            Path.home() / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "bin" / "colab",
            Path.home() / ".local" / "pipx" / "venvs" / "google-colab-cli" / "bin" / "colab",
        ])
    for cand in cands:
        if cand.is_file():
            return str(cand)
    hint = f" (configured: {explicit!r})" if explicit else ""
    raise FileNotFoundError(
        f"Could not locate executable `colab` CLI{hint}. Install via: pip install google-colab-cli"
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


def _colab_log_recent_network_error(since_ts: float, log_path_override: Optional[Path] = None) -> str:
    """Inspect the isolated profile's colab-cli debug log for recent network/SSL/proxy failures
    (e.g., ConnectionResetError 10054, SSLEOFError, ConnectTimeoutError during OAuth token refresh).
    Returns a concise diagnostic string if a network error occurred after `since_ts` without a later
    hard 401/invalid_grant or 200 OK."""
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
    last_net_ts = -1.0
    last_net_line = ""
    last_401_ts = -1.0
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
        elif NETWORK_ERR_RE.search(line):
            last_net_ts = cur_ts if cur_ts is not None else st.st_mtime
            last_net_line = line[:180]
        elif COLAB_LOG_200_RE.search(line):
            last_200_ts = cur_ts if cur_ts is not None else st.st_mtime

    if last_net_ts >= 0.0 and last_net_ts >= last_200_ts and last_net_ts >= last_401_ts:
        return f"Network/proxy error during OAuth/Colab request ({last_net_line})"
    return ""


def _classify_network_vs_auth(
    out: str,
    since_ts: float,
    log_path_override: Optional[Path] = None,
) -> tuple[str, str]:
    """Distinguish a genuine auth revocation/401 from a network/proxy outage disguised by colab-cli
    as 'No valid default credentials found'.

    Returns (kind, detail) where kind is one of: 'auth', 'network', 'other'.
    """
    log_401 = (
        _colab_log_recent_401(since_ts, log_path_override=log_path_override)
        if log_path_override is not None
        else _colab_log_recent_401(since_ts)
    )
    if HARD_AUTH_BLOCK_RE.search(out or "") or log_401:
        return "auth", (log_401 or out)
    if NETWORK_ERR_RE.search(out or ""):
        return "network", f"Network/proxy error: {out[:220]}"
    log_net = (
        _colab_log_recent_network_error(since_ts, log_path_override=log_path_override)
        if log_path_override is not None
        else _colab_log_recent_network_error(since_ts)
    )
    if log_net:
        return "network", log_net
    if AUTH_BLOCK_RE.search(out or ""):
        return "auth", out
    return "other", out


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
    except OSError as exc:
        return 127, f"OSError launching colab CLI ({colab_exe}): {type(exc).__name__}: {exc}"


def parse_sessions_output(output: str) -> list[dict[str, str]]:
    sessions: list[dict[str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        m = SESSION_LINE_RE.match(line)
        if m:
            sessions.append({k: (v or "").strip() for k, v in m.groupdict().items()})
    return sessions


def _is_clean_capacity_rejection(rc: int, timed_out: bool, out: str) -> bool:
    """Return True when Colab explicitly rejected allocation with HTTP 502/503/504 capacity exhaustion
    (not a timeout, disconnect, auth failure, 412 precondition, or entitlement block)."""
    if rc == 0 or timed_out:
        return False
    text = str(out or "")
    if not CAPACITY_503_RE.search(text):
        return False
    if (
        AUTH_BLOCK_RE.search(text)
        or VERIFY_BLOCK_RE.search(text)
        or BALANCE_BLOCK_RE.search(text)
        or ENTITLEMENT_BLOCK_RE.search(text)
        or PRECONDITION_412_RE.search(text)
        or NETWORK_ERR_RE.search(text)
    ):
        return False
    return True


def _resolve_sibling_venv_python(colab_exe: Optional[str]) -> Optional[str]:
    if not colab_exe:
        return None
    p = Path(colab_exe).expanduser()
    if not p.is_file():
        return None
    bases = [p]
    try:
        rp = p.resolve()
        if rp != p:
            bases.append(rp)
    except OSError:
        pass
    for bp in bases:
        for name in ("python.exe", "python3", "python"):
            cand = bp.with_name(name)
            if cand.is_file():
                return str(cand)
        if bp.parent.name.lower() in ("scripts", "bin"):
            for name in ("python.exe", "python3", "python"):
                cand = bp.parent.parent / name
                if cand.is_file():
                    return str(cand)
    return None


def _resolve_http_proxy_url() -> Optional[str]:
    """Return active HTTP/HTTPS proxy URL from env or OS registry; returns 'SOCKS_UNSUPPORTED' for SOCKS."""
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = (os.environ.get(k) or "").strip()
        if v:
            if v.lower().startswith(("socks4", "socks5")):
                return "SOCKS_UNSUPPORTED"
            return v if "://" in v else ("http://" + v)
    try:
        proxies = urllib.request.getproxies() or {}
        for k in ("https", "http"):
            v = str(proxies.get(k) or "").strip()
            if v:
                if v.lower().startswith(("socks4", "socks5")):
                    return "SOCKS_UNSUPPORTED"
                return v if "://" in v else ("http://" + v)
    except Exception:
        pass
    return None


def _uuid_to_colab_nbh(u: uuid.UUID) -> str:
    s = str(u).replace("-", "_")
    return s + ("." * max(0, 44 - len(s)))


def _strip_xssi(text: str) -> str:
    if text.startswith(")]}'\n"):
        return text[5:]
    if text.startswith(")]}'"):
        return text[4:].lstrip("\r\n")
    return text


class _PersistentColabAssigner:
    """Pure-stdlib persistent Keep-Alive HTTP client for Colab `/tun/m/assign` & `/tun/m/assignments`.

    Eliminates per-attempt Python/colab.exe cold starts, repeated `POST /token` OAuth refreshes
    (caches access_token in memory for ~57 min), and repeated TLS handshakes over slow proxies,
    raising effective server-queue duty cycle from ~54% to ~89% while reducing OAuth traffic >95%.
    """

    COLAB_HOST = "colab.research.google.com"

    def __init__(self, creds_path: Path) -> None:
        self._creds_path = Path(creds_path)
        self._creds_data: dict[str, Any] = {}
        self._access_token: str = ""
        self._token_expires_at: float = 0.0
        self._conn: Optional[http.client.HTTPSConnection] = None
        self._conn_lock = threading.Lock()
        self._ssl_ctx = ssl.create_default_context()
        self._proxy_url: Optional[str] = None
        self._ready = False
        self._load_creds()

    def _load_creds(self) -> None:
        try:
            raw = json.loads(self._creds_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        if raw.get("refresh_token") and raw.get("client_id") and raw.get("client_secret"):
            self._creds_data = raw
            self._proxy_url = _resolve_http_proxy_url()
            self._ready = self._proxy_url != "SOCKS_UNSUPPORTED"

    @property
    def available(self) -> bool:
        return self._ready

    def close(self) -> None:
        with self._conn_lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def abort_inflight(self) -> None:
        """Forcibly close the active socket so an in-flight blocking POST returns immediately."""
        conn = self._conn
        if conn is not None:
            try:
                sock = getattr(conn, "sock", None)
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        self._conn = None

    def _refresh_token(self, timeout: float = 20.0) -> str:
        proxy_url = _resolve_http_proxy_url()
        if proxy_url == "SOCKS_UNSUPPORTED":
            raise RuntimeError("SOCKS proxy unsupported by persistent assigner")
        self._proxy_url = proxy_url
        form = urllib.parse.urlencode(
            {
                "client_id": str(self._creds_data["client_id"]).strip(),
                "client_secret": str(self._creds_data["client_secret"]).strip(),
                "refresh_token": str(self._creds_data["refresh_token"]).strip(),
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            method="POST",
        )
        if proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
        else:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")[:300]
            raise RuntimeError(f"RefreshError: HTTP {exc.code} {body}") from exc
        tok = str(data.get("access_token") or "").strip()
        exp_in = float(data.get("expires_in") or 3500)
        if not tok:
            raise RuntimeError("RefreshError: OAuth response missing access_token")
        self._access_token = tok
        self._token_expires_at = time.time() + max(120.0, exp_in - 180.0)
        return tok

    def _get_token(self, *, force_refresh: bool = False, timeout: float = 20.0) -> str:
        if not force_refresh and self._access_token and time.time() < self._token_expires_at:
            return self._access_token
        return self._refresh_token(timeout=timeout)

    def _open_conn(self, timeout: float) -> http.client.HTTPSConnection:
        proxy_url = _resolve_http_proxy_url()
        self._proxy_url = proxy_url
        if proxy_url and proxy_url != "SOCKS_UNSUPPORTED":
            u = urllib.parse.urlsplit(proxy_url)
            p_host = u.hostname or "127.0.0.1"
            p_port = u.port or (443 if u.scheme == "https" else 80)
            tunnel_headers: dict[str, str] = {}
            if u.username is not None:
                raw_auth = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
                b64 = base64.b64encode(raw_auth.encode("utf-8")).decode("ascii")
                tunnel_headers["Proxy-Authorization"] = f"Basic {b64}"
            conn = http.client.HTTPSConnection(p_host, p_port, timeout=timeout, context=self._ssl_ctx)
            conn.set_tunnel(self.COLAB_HOST, 443, headers=tunnel_headers or None)
            return conn
        return http.client.HTTPSConnection(self.COLAB_HOST, 443, timeout=timeout, context=self._ssl_ctx)

    def _request_colab(
        self,
        method: str,
        path: str,
        *,
        headers: Optional[dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: float = 35.0,
        retry_stale_conn: bool = True,
    ) -> tuple[int, str, str]:
        """Issue one HTTPS request over the persistent Keep-Alive connection.
        Returns (http_status, reason, response_text)."""
        token = self._get_token(timeout=min(20.0, timeout))
        for auth_try in range(2):
            req_headers = {
                "Host": self.COLAB_HOST,
                "Accept": "application/json",
                "X-Colab-Client-Agent": "colab-cli",
                "Connection": "keep-alive",
                "Authorization": f"Bearer {token}",
            }
            if headers:
                req_headers.update(headers)
            if method.upper() == "POST" and body is None:
                body = b"{}"
            max_conn_tries = 2 if retry_stale_conn else 1
            for conn_try in range(max_conn_tries):
                conn = self._conn
                reused = conn is not None
                if conn is None:
                    conn = self._open_conn(timeout=timeout)
                    self._conn = conn
                else:
                    conn.timeout = timeout
                    if getattr(conn, "sock", None) is not None:
                        try:
                            conn.sock.settimeout(timeout)
                        except OSError:
                            pass
                try:
                    conn.request(method.upper(), path, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    st_code = int(resp.status)
                    reason = str(resp.reason or "")
                    if resp.will_close:
                        self.close()
                    if st_code == 401 and auth_try == 0:
                        token = self._get_token(force_refresh=True, timeout=min(20.0, timeout))
                        break
                    return st_code, reason, raw_body
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    http.client.CannotSendRequest,
                    http.client.ResponseNotReady,
                    BrokenPipeError,
                    ConnectionResetError,
                    ConnectionAbortedError,
                ):
                    self.close()
                    if reused and conn_try + 1 < max_conn_tries:
                        continue
                    raise
                except Exception:
                    self.close()
                    raise
        return 401, "Unauthorized", "HTTP 401 Unauthorized"

    def list_assignments_raw(self, timeout: float = 25.0) -> tuple[int, Any]:
        st, reason, body = self._request_colab("GET", "/tun/m/assignments?authuser=0", timeout=timeout)
        if st != 200:
            return st, f"HTTP {st} {reason}: {body[:240]}"
        cleaned = _strip_xssi(body).strip()
        return 200, json.loads(cleaned) if cleaned else {"assignments": []}

    def assign(
        self,
        gpu: str,
        session_name: str,
        *,
        high_mem: bool = False,
        timeout_s: float = 120.0,
    ) -> tuple[int, str, Optional[dict[str, Any]]]:
        """Execute GET + POST `/tun/m/assign` directly over Keep-Alive HTTPS.
        Returns (rc, colab_style_output, allocated_payload_or_None)."""
        gpu_u = str(gpu or "").strip().upper()
        nbh = _uuid_to_colab_nbh(uuid.uuid4())
        qs_params = [("nbh", nbh), ("variant", "GPU"), ("accelerator", gpu_u)]
        if high_mem and gpu_u not in HIGH_MEM_ONLY_GPUS:
            qs_params.append(("shape", "hm"))
        qs_params.append(("authuser", "0"))
        path = "/tun/m/assign?" + urllib.parse.urlencode(qs_params)
        prefix_line = f"[colab] Creating session '{session_name}'..."

        st_get, reason_get, body_get = self._request_colab(
            "GET", path, timeout=min(30.0, timeout_s), retry_stale_conn=True
        )
        if st_get != 200:
            return 1, f"{prefix_line}\n{self._format_http_err(st_get, reason_get, body_get, gpu_u)}", None

        cleaned_get = _strip_xssi(body_get).strip()
        try:
            get_data = json.loads(cleaned_get) if cleaned_get else {}
        except ValueError:
            return 1, f"{prefix_line}\nInvalid JSON from GET /tun/m/assign: {body_get[:240]}", None

        if isinstance(get_data, dict) and get_data.get("endpoint") and get_data.get("runtimeProxyInfo"):
            return 0, f"{prefix_line}\n[colab] Session READY.", get_data

        xsrf = str(get_data.get("token") or "").strip() if isinstance(get_data, dict) else ""
        if not xsrf:
            return 1, f"{prefix_line}\nMissing XSRF token from GET /tun/m/assign: {cleaned_get[:240]}", None

        # Never blindly retry POST on disconnect because server may have allocated the VM.
        st_post, reason_post, body_post = self._request_colab(
            "POST",
            path,
            headers={"X-Goog-Colab-Token": xsrf},
            body=b"{}",
            timeout=timeout_s,
            retry_stale_conn=False,
        )
        if st_post == 200:
            cleaned_post = _strip_xssi(body_post).strip()
            try:
                post_data = json.loads(cleaned_post) if cleaned_post else {}
            except ValueError:
                post_data = {}
            return 0, f"{prefix_line}\n[colab] Session READY.", post_data if isinstance(post_data, dict) else None

        return 1, f"{prefix_line}\n{self._format_http_err(st_post, reason_post, body_post, gpu_u)}", None

    @staticmethod
    def _format_http_err(status: int, reason: str, body: str, gpu_u: str) -> str:
        if status in (502, 503, 504):
            return (
                f"[colab] Backend returned HTTP {status} while allocating {gpu_u}. "
                "If this is a newly entitled or first-time Colab account, open "
                "https://colab.research.google.com/ once in a browser to accept the Colab Terms of Service. "
                "Otherwise, capacity for this runtime may be temporarily unavailable; wait and retry."
            )
        if status == 412:
            return (
                "[colab] Allocation refused (precondition failed): HTTP 412. "
                "This can mean too many active sessions, or a temporary usage or capacity limit."
            )
        if status == 400:
            return (
                f"[colab] Backend rejected accelerator '{gpu_u}' (HTTP 400). "
                "You may not have quota or entitlement for this accelerator on your account."
            )
        if status in (401, 403):
            return f"[colab] HTTP {status} {reason}: {body[:260]}"
        return f"[colab] HTTP {status} {reason}: {body[:300]}"


def _register_assigned_session_locally(
    colab_exe: str,
    auth: str,
    session_name: str,
    payload: Optional[dict[str, Any]],
) -> bool:
    """Persist a direct-assigned Colab runtime into local `sessions.json` so `colab exec/upload/status`
    recognize it immediately (works in both venv Python and PyInstaller frozen builds)."""
    if not isinstance(payload, dict):
        return False
    ep = str(payload.get("endpoint") or "").strip()
    rpi = payload.get("runtimeProxyInfo") if isinstance(payload.get("runtimeProxyInfo"), dict) else {}
    tok = str(rpi.get("token") or "").strip()
    url = str(rpi.get("url") or "").strip()
    if not (ep and tok and url):
        return False
    acc = str(payload.get("accelerator") or "NONE").strip().upper()
    var_raw = payload.get("variant")
    var_map = {0: "DEFAULT", 1: "GPU", 2: "TPU"}
    variant = var_map.get(var_raw, str(var_raw or "GPU").upper())
    shape_raw = payload.get("machineShape")
    shape_map = {0: "STANDARD", 1: "HIGH_RAM"}
    mshape = shape_map.get(shape_raw, str(shape_raw or "STANDARD").upper())
    exp_sec = int(rpi.get("tokenExpiresInSeconds") or 3600)
    exp_iso = (datetime.now(timezone.utc) + timedelta(seconds=exp_sec)).isoformat()

    entry = {
        "name": session_name,
        "token": tok,
        "url": url,
        "endpoint": ep,
        "token_expires_at": exp_iso,
        "variant": variant,
        "accelerator": acc,
        "machine_shape": mshape,
        "kernel_id": None,
        "session_id": None,
        "last_execution": None,
        "running": None,
    }

    py = _resolve_sibling_venv_python(colab_exe)
    if py:
        code = (
            "import json, sys\n"
            "from colab_cli.common import State\n"
            "from colab_cli.state import SessionState\n"
            "d = json.loads(sys.stdin.read())\n"
            "st = State()\n"
            "st.store.add(SessionState(**d))\n"
        )
        try:
            p = subprocess.run(
                [py, "-B", "-c", code],
                input=json.dumps(entry),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                env=_base_env(),
                **_no_window_kwargs(),
            )
            if p.returncode == 0:
                return True
        except Exception:
            pass

    # Fallback: atomic direct write to ~/.config/colab-cli/sessions.json
    home = (os.environ.get("USERPROFILE") or os.environ.get("HOME") or "").strip()
    sess_file = (Path(home) if home else Path.home()) / ".config" / "colab-cli" / "sessions.json"
    try:
        cur = json.loads(sess_file.read_text(encoding="utf-8-sig")) if sess_file.is_file() else {}
        if not isinstance(cur, dict):
            cur = {}
    except (OSError, ValueError):
        cur = {}
    cur[session_name] = entry
    try:
        _atomic_write_json(sess_file, cur)
        return True
    except OSError:
        return False


def adopt_orphan_session(
    endpoint: str,
    preferred_name: str,
    auth: str,
    colab_exe: Optional[str] = None,
) -> Optional[str]:
    """Adopt a server-side assignment missing from local sessions.json (shown as `[?]`).
    Works in both venv Python (direct import) and PyInstaller frozen builds (sibling venv subprocess)."""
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
    except ImportError:
        py = _resolve_sibling_venv_python(colab_exe)
        if not py:
            return None
        code = (
            "import sys\n"
            "from colab_cli.auth import AuthProvider\n"
            "from colab_cli.common import State\n"
            "from colab_cli.state import SessionState\n"
            "st = State()\n"
            "st.auth_provider = AuthProvider(sys.argv[1])\n"
            "st.use_public_api = False\n"
            "for a in st.client.list_assignments():\n"
            "    if a.endpoint == sys.argv[2]:\n"
            "        info = a.runtime_proxy_info\n"
            "        st.store.add(SessionState(\n"
            "            name=sys.argv[3], token=info.token, url=info.url,\n"
            "            endpoint=a.endpoint, token_expires_at=info.expires_at(),\n"
            "            variant=a.variant.name, accelerator=a.accelerator.value,\n"
            "            machine_shape=a.machine_shape.name,\n"
            "        ))\n"
            "        raise SystemExit(0)\n"
            "raise SystemExit(3)\n"
        )
        try:
            p = subprocess.run(
                [py, "-B", "-c", code, auth, endpoint, preferred_name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                env=_base_env(),
                **_no_window_kwargs(),
            )
            if p.returncode == 0:
                return preferred_name
        except Exception:
            return None
    except Exception:
        return None
    return None


def _is_lock_perm_error(text: str) -> bool:
    low = str(text or "").lower()
    return (
        ("settings.json.lock" in low or "sessions.json.lock" in low)
        and any(k in low for k in ("permissionerror", "winerror 5", "access is denied", "拒绝访问"))
    )


def check_target_session(
    colab_exe: str,
    auth: str,
    target_gpus: set[str],
    session_prefix: str,
    assigner: Optional[_PersistentColabAssigner] = None,
) -> tuple[Optional[dict[str, str]], list[dict[str, str]], Optional[str], str]:
    """Return (matched_session, all_sessions, block_reason, raw_output)."""
    check_ts = time.time()
    rc, out = _run_quick_colab(colab_exe, auth, ["sessions"], timeout_s=35.0)
    if rc != 0 and assigner is not None and _is_lock_perm_error(out):
        try:
            st_a, data_a = assigner.list_assignments_raw(timeout=25.0)
            if st_a == 200 and isinstance(data_a, dict):
                home = (os.environ.get("USERPROFILE") or os.environ.get("HOME") or "").strip()
                sf = (Path(home) if home else Path.home()) / ".config" / "colab-cli" / "sessions.json"
                name_by_ep: dict[str, str] = {}
                try:
                    if sf.is_file():
                        raw_s = json.loads(sf.read_text(encoding="utf-8-sig"))
                        if isinstance(raw_s, dict):
                            for sn, sv in raw_s.items():
                                if isinstance(sv, dict) and sv.get("endpoint"):
                                    name_by_ep[str(sv["endpoint"]).strip()] = str(sn).strip()
                except (OSError, ValueError):
                    pass
                synth_lines = []
                for a in data_a.get("assignments") or []:
                    if not isinstance(a, dict) or not a.get("endpoint"):
                        continue
                    ep = str(a["endpoint"]).strip()
                    acc = str(a.get("accelerator") or "NONE").upper()
                    hw = "CPU" if acc in ("", "NONE") else acc
                    sh = "High-RAM" if a.get("machineShape") in (1, "HIGH_RAM") else "Standard"
                    var = {0: "DEFAULT", 1: "GPU", 2: "TPU"}.get(a.get("variant"), "GPU")
                    nm = name_by_ep.get(ep, "?")
                    synth_lines.append(f"[{nm}] {ep} | Hardware: {hw} | Shape: {sh} | Variant: {var}")
                rc = 0
                out = "\n".join(synth_lines)
        except Exception:
            pass
    if rc == 127 and CLI_EXEC_ERR_RE.search(out):
        return None, [], "blocked_cli_error", out
    if VERIFY_BLOCK_RE.search(out):
        return None, [], "blocked_verification", out
    if rc != 0 or AUTH_BLOCK_RE.search(out):
        kind, detail = _classify_network_vs_auth(out, check_ts)
        if kind == "network":
            return None, [], "transient_network", detail
        if kind == "auth":
            return None, [], "blocked_auth", detail
        if rc != 0:
            return None, [], None, out

    all_sessions = parse_sessions_output(out)
    for sess in all_sessions:
        hw = sess["hardware"].upper()
        if hw in target_gpus:
            if sess["name"] == "?":
                desired = f"{session_prefix}-{hw.lower()}"
                adopted = adopt_orphan_session(sess["endpoint"], desired, auth, colab_exe=colab_exe)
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

    IMPORTANT:
    - `colab whoami` only calls Google OAuth `/userinfo`, which still succeeds even when
      Colab rejects `/tun/m/*` with HTTP 401 (e.g., token missing `colaboratory` scope or revoked).
      Therefore recovery requires BOTH `colab whoami` AND a real Colab API call (`colab sessions`)
      to succeed without HTTP 401.
    - Conversely, `colab-cli` catches network/SSL/proxy errors during `creds.refresh()` and prints
      the misleading 'No valid default credentials found' message. If every failed check is caused
      by a network/proxy error (not a genuine 401/invalid_grant), return `(False, "TRANSIENT_NETWORK: ...")`
      so the caller enters retry/backoff instead of falsely locking the account as `blocked_auth`.
    Returns (recovered, last_diagnostic_output).
    """
    last_out = ""
    hard_auth_seen = False
    network_err_seen = False
    for idx, wait_s in enumerate(delays, 1):
        if _interruptible_sleep(wait_s, stop_file):
            return False, "Interrupted while re-checking auth"
        check_ts = time.time()
        rc, out = _run_quick_colab(colab_exe, auth, ["whoami"], timeout_s=35.0)
        last_out = out
        if rc == 0 and "Email:" in out:
            email_line = next((l.strip() for l in out.splitlines() if "Email:" in l), "ok")
            sess_ts = time.time()
            s_rc, s_out = _run_quick_colab(colab_exe, auth, ["sessions"], timeout_s=35.0)
            s_kind, s_detail = _classify_network_vs_auth(s_out, sess_ts)
            if s_rc == 0 and s_kind == "other":
                _append_log(
                    log_path,
                    f"Transient auth refresh blip recovered on check #{idx} ({email_line}, sessions OK); continuing.",
                )
                return True, out
            if s_kind == "network":
                network_err_seen = True
                last_out = f"TRANSIENT_NETWORK: {email_line} | {s_detail[:260]}"
                _append_log(
                    log_path,
                    f"Auth check #{idx}/{len(delays)}: whoami OK ({email_line}) but network/proxy error on sessions: {s_detail[:240]}",
                )
                continue
            hard_auth_seen = True
            reason = s_detail if s_detail != s_out else (" | ".join(l.strip() for l in s_out.splitlines() if l.strip())[-280:] or f"sessions rc={s_rc}")
            last_out = f"{email_line} | Colab backend unauthorized: {reason}"
            _append_log(
                log_path,
                f"Auth check #{idx}/{len(delays)}: whoami OK ({email_line}) but Colab API rejected (rc={s_rc}): {reason[:260]}",
            )
            continue

        w_kind, w_detail = _classify_network_vs_auth(out, check_ts)
        if w_kind == "network":
            network_err_seen = True
            last_out = f"TRANSIENT_NETWORK: {w_detail[:280]}"
            _append_log(
                log_path,
                f"Auth check #{idx}/{len(delays)} hit network/proxy error (not revoked auth): {w_detail[:260]}",
            )
            continue
        if HARD_AUTH_BLOCK_RE.search(w_detail):
            hard_auth_seen = True
        _append_log(
            log_path,
            f"Auth check #{idx}/{len(delays)} failed (rc={rc}): "
            + " | ".join(l.strip() for l in out.splitlines() if l.strip())[-300:],
        )
    if network_err_seen and not hard_auth_seen:
        if not last_out.startswith("TRANSIENT_NETWORK:"):
            last_out = f"TRANSIENT_NETWORK: {last_out[:280]}"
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
    parser.add_argument("--capacity-delay-min", type=float, default=2.0, help="Min delay after long-queued HTTP 503 (s)")
    parser.add_argument("--capacity-delay-max", type=float, default=4.5, help="Max delay after long-queued HTTP 503 (s)")
    parser.add_argument("--timeout-delay-min", type=float, default=2.0, help="Min delay after cancelled timeout (s)")
    parser.add_argument("--timeout-delay-max", type=float, default=5.0, help="Max delay after cancelled timeout (s)")
    parser.add_argument("--reconcile-every", type=int, default=15, help="Periodic sessions reconciliation interval on clean 503s")
    parser.add_argument("--no-fast-assign", action="store_true", default=False, help="Disable persistent Keep-Alive direct assigner")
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

    colab_exe = ""
    fast_assigner: Optional[_PersistentColabAssigner] = None
    try:
        try:
            colab_exe = _find_colab_exe(args.colab_exe)
        except FileNotFoundError as exc:
            msg = str(exc)
            _append_log(log_path, f"STOPPED (blocked_cli_error): {msg}")
            save_status(state="blocked_cli_error", last_event="Colab CLI 不可用", last_error=msg)
            return 2

        cred_env = (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
        if (
            not args.no_fast_assign
            and args.auth == "adc"
            and cred_env
            and Path(cred_env).is_file()
        ):
            cand_assigner = _PersistentColabAssigner(Path(cred_env))
            if cand_assigner.available:
                fast_assigner = cand_assigner

        mode_tag = "fast_keepalive" if fast_assigner is not None else "cli_subprocess"
        _append_log(
            log_path,
            f"Starting Colab GPU provisioner | PID={os.getpid()} | GPUs={target_gpu_list} | "
            f"high_mem={args.high_mem} | timeout={args.min_timeout}-{args.max_timeout}s | "
            f"max_attempts={'unlimited' if args.max_attempts == 0 else args.max_attempts} | mode={mode_tag}",
        )

        # Clear stale success.json only if no target session exists on server.
        net_wait_streak = 0
        while True:
            if _stop_requested or stop_file.exists():
                _append_log(log_path, "Stop requested via signal or STOP file. Exiting cleanly.")
                save_status(state="stopped_by_user", last_event="Stopped by user")
                return 0
            save_status(state="checking_existing", last_event="Checking existing server sessions")
            matched, existing, block, raw_sess = (
                check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix, assigner=fast_assigner)
                if fast_assigner is not None
                else check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix)
            )
            if block == "transient_network":
                net_wait_streak += 1
                wait_s = min(60.0, 15.0 * net_wait_streak)
                compact_net = " | ".join(l.strip() for l in raw_sess.splitlines() if l.strip())[:300]
                _append_log(
                    log_path,
                    f"Network/proxy unavailable during startup check #{net_wait_streak} (not an auth revoke); "
                    f"retrying in {wait_s:.0f}s: {compact_net}",
                )
                save_status(
                    state="waiting_network",
                    last_event=f"代理/网络暂时中断（第 {net_wait_streak} 次），{wait_s:.0f}s 后自动重连",
                    last_error=compact_net,
                )
                if _interruptible_sleep(wait_s, stop_file):
                    _append_log(log_path, "Stop requested while waiting for network. Exiting cleanly.")
                    save_status(state="stopped_by_user", last_event="Stopped by user")
                    return 0
                continue
            if block == "blocked_auth":
                recovered, whoami_out = verify_auth_recovered(colab_exe, args.auth, log_path, stop_file)
                if whoami_out.startswith("TRANSIENT_NETWORK:"):
                    net_wait_streak += 1
                    wait_s = min(60.0, 15.0 * net_wait_streak)
                    _append_log(
                        log_path,
                        f"Startup auth check confirmed network/proxy outage (not revoked auth); retrying in {wait_s:.0f}s: {whoami_out[:260]}",
                    )
                    save_status(
                        state="waiting_network",
                        last_event=f"代理/网络暂时中断，{wait_s:.0f}s 后自动重连",
                        last_error=whoami_out[:300],
                    )
                    if _interruptible_sleep(wait_s, stop_file):
                        save_status(state="stopped_by_user", last_event="Stopped by user")
                        return 0
                    continue
                if not recovered:
                    _append_log(log_path, f"STOPPED (blocked_auth): {raw_sess} || whoami: {whoami_out}")
                    save_status(state="blocked_auth", last_event="blocked_auth", last_error=f"{raw_sess} | {whoami_out}")
                    return 2
                matched, existing, block, raw_sess = (
                    check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix, assigner=fast_assigner)
                    if fast_assigner is not None
                    else check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix)
                )
                if block == "transient_network":
                    continue
            break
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

            timed_out = False
            interrupted = False
            out = ""
            rc = -1
            direct_payload: Optional[dict[str, Any]] = None

            if fast_assigner is not None:
                res_box: dict[str, Any] = {}

                def _run_direct() -> None:
                    try:
                        r_rc, r_out, r_pay = fast_assigner.assign(
                            gpu, session_name, high_mem=args.high_mem, timeout_s=float(timeout_s)
                        )
                        res_box["rc"] = r_rc
                        res_box["out"] = r_out
                        res_box["payload"] = r_pay
                    except Exception as exc:
                        res_box["exc"] = exc

                t_req = threading.Thread(target=_run_direct, daemon=True)
                t_req.start()
                while t_req.is_alive():
                    elapsed = time.monotonic() - t0
                    if _stop_requested or stop_file.exists():
                        interrupted = True
                        fast_assigner.abort_inflight()
                        break
                    if elapsed >= timeout_s:
                        timed_out = True
                        fast_assigner.abort_inflight()
                        break
                    t_req.join(timeout=0.35)
                if not t_req.is_alive():
                    if "exc" in res_box:
                        exc_obj = res_box["exc"]
                        rc = 1
                        out = f"[colab] Creating session '{session_name}'...\n{type(exc_obj).__name__}: {exc_obj}"
                    else:
                        rc = int(res_box.get("rc", 1))
                        out = str(res_box.get("out") or "").strip()
                        direct_payload = res_box.get("payload")
                else:
                    t_req.join(timeout=2.0)
                    if timed_out:
                        rc = 124
                        out = f"[colab] Creating session '{session_name}'...\nTimed out after {timeout_s}s."
                if rc == 0 and direct_payload:
                    _register_assigned_session_locally(colab_exe, args.auth, session_name, direct_payload)
            else:
                try:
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
                except OSError as exc:
                    msg = f"OSError launching colab CLI ({colab_exe}): {type(exc).__name__}: {exc}"
                    _append_log(log_path, f"STOPPED (blocked_cli_error): {msg}")
                    save_status(state="blocked_cli_error", last_event="Colab CLI 无法启动", last_error=msg)
                    return 2

                out_chunks: list[str] = []
                drain_thread: Optional[threading.Thread] = None
                if proc.stdout is not None:
                    out_chunks, drain_thread = _start_pipe_drainer(proc.stdout)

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

                if drain_thread is not None:
                    drain_thread.join(timeout=5.0)
                out = "".join(out_chunks).strip()
                rc = proc.returncode if proc.returncode is not None else -1

            elapsed_s = round(time.monotonic() - t0, 2)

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

            clean_cap_503 = _is_clean_capacity_rejection(rc, timed_out, out)
            reconcile_every = max(1, int(args.reconcile_every or 15))
            need_reconcile = (not clean_cap_503) or (run_attempts % reconcile_every == 0)

            matched: Optional[dict[str, str]] = None
            existing: list[dict[str, str]] = []
            block: Optional[str] = None
            raw_sess = ""
            if need_reconcile:
                # Reconcile server state after success, timeout, ambiguous error, 412, or periodic check.
                time.sleep(2.0)
                matched, existing, block, raw_sess = (
                    check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix, assigner=fast_assigner)
                    if fast_assigner is not None
                    else check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix)
                )
                if matched:
                    src = "allocated" if rc == 0 else f"reconciled_after_{outcome}"
                    return finalize_success(matched, src)

            if rc == 0:
                if direct_payload and direct_payload.get("endpoint"):
                    fb_sess = {
                        "name": session_name,
                        "endpoint": str(direct_payload["endpoint"]),
                        "hardware": str(direct_payload.get("accelerator") or gpu).upper(),
                        "shape": "High-RAM" if args.high_mem else "Standard",
                        "variant": "GPU",
                    }
                    return finalize_success(fb_sess, "allocated")
                _append_log(
                    log_path,
                    f"Warning: `colab new` exited 0 but `colab sessions` did not list target GPU yet: {raw_sess}",
                )

            if block == "transient_network":
                compact_net = " | ".join(l.strip() for l in raw_sess.splitlines() if l.strip())[:300]
                wait_s = 30.0
                _append_log(
                    log_path,
                    f"Network/proxy error after Attempt #{attempt} (not revoked auth); waiting {wait_s:.0f}s before retry: {compact_net}",
                )
                save_status(
                    state="waiting_network",
                    last_gpu=gpu,
                    last_outcome=outcome,
                    last_elapsed_s=elapsed_s,
                    last_timeout_s=timeout_s,
                    last_event=f"Attempt #{attempt}: 代理/网络暂时中断，{wait_s:.0f}s 后自动重连",
                    last_error=compact_net,
                )
                if _interruptible_sleep(wait_s, stop_file):
                    _append_log(log_path, "Stop requested during network backoff. Exiting cleanly.")
                    save_status(state="stopped_by_user", last_event="Stopped by user")
                    return 0
                continue

            out_kind, out_detail = _classify_network_vs_auth(out, attempt_wall_ts) if (rc != 0 or timed_out) else ("other", "")
            if out_kind == "network":
                compact_net = " | ".join(l.strip() for l in out_detail.splitlines() if l.strip())[:300]
                wait_s = 30.0
                _append_log(
                    log_path,
                    f"Network/proxy error on Attempt #{attempt} (not revoked auth); waiting {wait_s:.0f}s before retry: {compact_net}",
                )
                save_status(
                    state="waiting_network",
                    last_gpu=gpu,
                    last_outcome=outcome,
                    last_elapsed_s=elapsed_s,
                    last_timeout_s=timeout_s,
                    last_event=f"Attempt #{attempt}: 代理/网络暂时中断，{wait_s:.0f}s 后自动重连",
                    last_error=compact_net,
                )
                if _interruptible_sleep(wait_s, stop_file):
                    _append_log(log_path, "Stop requested during network backoff. Exiting cleanly.")
                    save_status(state="stopped_by_user", last_event="Stopped by user")
                    return 0
                continue

            if block == "blocked_auth" or (block is None and out_kind == "auth"):
                auth_detail = raw_sess if block == "blocked_auth" else (out_detail or compact_out)
                compact_detail = " | ".join(l.strip() for l in auth_detail.splitlines() if l.strip())[-500:]
                _append_log(
                    log_path,
                    f"Possible auth/401 error after Attempt #{attempt}: {compact_detail}",
                )
                recovered, whoami_out = verify_auth_recovered(
                    colab_exe, args.auth, log_path, stop_file
                )
                if whoami_out.startswith("TRANSIENT_NETWORK:"):
                    wait_s = 30.0
                    _append_log(
                        log_path,
                        f"Auth re-check confirmed network/proxy outage (not revoked auth); waiting {wait_s:.0f}s before retry: {whoami_out[:260]}",
                    )
                    save_status(
                        state="waiting_network",
                        last_gpu=gpu,
                        last_outcome=outcome,
                        last_elapsed_s=elapsed_s,
                        last_timeout_s=timeout_s,
                        last_event=f"Attempt #{attempt}: 代理/网络暂时中断，{wait_s:.0f}s 后自动重连",
                        last_error=whoami_out[:300],
                    )
                    if _interruptible_sleep(wait_s, stop_file):
                        save_status(state="stopped_by_user", last_event="Stopped by user")
                        return 0
                    continue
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
                matched, existing, block, raw_sess = (
                    check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix, assigner=fast_assigner)
                    if fast_assigner is not None
                    else check_target_session(colab_exe, args.auth, target_gpu_set, args.session_prefix)
                )
                if matched:
                    return finalize_success(matched, f"reconciled_after_auth_recovery")
                if block == "transient_network":
                    continue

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

            if PRECONDITION_412_RE.search(out):
                if existing:
                    occ = ", ".join(f"{s['hardware']}({s['endpoint']})" for s in existing)
                    msg_412 = f"HTTP 412: 已有其他活跃实例占坑 ({occ})，请先点击「释放」销毁占位实例后再抢占"
                    _append_log(log_path, f"STOPPED (blocked_session_limit): {msg_412}")
                    save_status(
                        state="blocked_session_limit",
                        last_gpu=gpu,
                        last_outcome=outcome,
                        last_elapsed_s=elapsed_s,
                        last_timeout_s=timeout_s,
                        last_event=f"已有活跃实例占坑 (412): {occ}",
                        last_error=msg_412,
                    )
                    return 2
                # No active session listed -> temporary Colab quota precondition; back off politely
                delay_s = 60.0
                _append_log(log_path, f"HTTP 412 without active sessions; backing off {delay_s:.0f}s...")
                save_status(
                    state="waiting_retry",
                    last_gpu=gpu,
                    last_outcome=outcome,
                    last_elapsed_s=elapsed_s,
                    last_timeout_s=timeout_s,
                    last_error=compact_out,
                    next_retry_delay_s=delay_s,
                    last_event=f"Attempt #{attempt} [{gpu}] HTTP 412 配额受限，{delay_s:.0f}s 后重试",
                )
                if _interruptible_sleep(delay_s, stop_file):
                    _append_log(log_path, "Stop requested during 412 cooldown. Exiting cleanly.")
                    save_status(state="stopped_by_user", last_event="Stopped by user")
                    return 0
                continue

            if timed_out:
                delay_s = random.uniform(args.timeout_delay_min, args.timeout_delay_max)
            elif clean_cap_503 and elapsed_s >= 15.0:
                # Server already paced us for ~30s in the GPU allocator queue; use short jitter to maximize duty cycle.
                delay_s = random.uniform(args.capacity_delay_min, args.capacity_delay_max)
            else:
                delay_s = random.uniform(args.fail_delay_min, args.fail_delay_max)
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
    except Exception as exc:
        import traceback

        err_summary = f"{type(exc).__name__}: {exc}"
        tb_tail = " | ".join(
            line.strip() for line in traceback.format_exc().splitlines()[-4:] if line.strip()
        )
        try:
            _append_log(log_path, f"CRASH (unhandled exception): {err_summary} || {tb_tail[:360]}")
        except OSError:
            pass
        try:
            save_status(
                state="crashed",
                last_event=f"抢占进程异常崩溃: {err_summary[:140]}",
                last_error=err_summary[:320],
            )
        except OSError:
            pass
        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        if fast_assigner is not None:
            try:
                fast_assigner.close()
            except Exception:
                pass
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
