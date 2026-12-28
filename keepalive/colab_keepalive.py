#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Qwen4 / Colab 实例保活脚本
==========================

背景（来自 Antigravity 会话「Colab 实例自动重试脚本」2026-12-08 的结论）：
  - Colab 空闲回收看的是 Jupyter 内核执行活动：内核回到 IDLE 约 25 分钟
    实例即被回收。
  - 经 your-domain.example / Cloudflare 隧道打到 18080 端口的 HTTP 推理请求
    不算内核活动，只发 hello 保不住实例。
  - 真正防回收的是 colab exec 制造内核执行活动（Antigravity 挂着的
    tail -f 日志流就是这种机制，实例因此保持 BUSY (exec(stdin))）。

每轮保活做两层：
  1) 持久保活流（防回收，关键层；v2.4 起替代逐轮 echo 心跳）
     空闲回收看内核执行活动：IDLE 约 25 分钟即回收，hello 不算。
     方案 = 挂一条 colab exec --timeout 0 的 tail -F 日志流，cell 永不
     结束 -> 内核持续 BUSY、永不空闲（Antigravity README 第 6 步同款机制，
     实测稳定）。每轮巡检：
       IDLE/其他 -> 挂流（PID 记 colab_stream.pid；流进程独立于本脚本，
                    脚本重启/退出不丢；循环死了流也继续保 BUSY）；
       BUSY      -> 我们的流活着 = 正常；死了 = 外部流（如 Antigravity
                    的 tail -f）维持中，转 IDLE 时本脚本自动接管。
     cell 内容可用配置 keepalive_stream_cmd 更换（默认 tail llama-server 日志）。
     CLI quirks（实测）：BUSY 时新 exec 排队；cell 跑完后 exec 常不退出
     （--timeout 只是空闲上限）——tail -F 永不结束，正合此性。
  2) 模拟对话（模型保温 + 全链路验证）
     POST <sg_openai_base_url>/chat/completions 发 "hello"（max_tokens=8），
     验证 本机 -> your-domain.example(新加坡VPS) -> SSH 隧道 -> llama-server:18080。

Colab 代理（colab_proxy —— 不开 Verge 也能连 Google）：
  - "auto"（默认），按顺序三分支：
      1. 系统代理存在且端口存活（Verge 系统代理模式）-> 不注入，
         colab CLI 自会走系统代理（实测 REST 走注册表代理、
         WS 连 runtime proxy 主机可直连）；
      2. 直连探测 colab.research.google.com:443 通（TUN/直连路由）
         -> 不注入；
      3. 否则 -> 给 colab 子进程注入 HTTP_PROXY/HTTPS_PROXY =
         vps_proxy_url（dreammeet VPS 上的 tinyproxy:3128；
         需腾讯云轻量防火墙放行 TCP 3128）。
  - 显式 URL（如 "http://YOUR_VPS_IP:3128"）：永远走该代理。
  - 空串 ""：永远直连。
  发往 your-domain.example 的 hello 始终直连（VPS 国内可直连，实测）。

连接信息来源（每轮重新解析，实例重建/重新部署后自动跟随）：
  1. 同目录 colab_config.json（可选；与 colab_provision.py 共享。键：
     session / colab_exe / colab_auth / provisioner_dir /
     sg_openai_base_url / api_key / model / colab_proxy / vps_proxy_url /
     min_interval / max_interval / provision）
  2. provisioner state/success.json      -> session 名
  3. provisioner state/deploy_result.json -> api_key / sg_openai_base_url / model_alias
  4. 脚本内置默认值（兜底）

用法：
  python colab_keepalive.py start    # 启动后台保活（幂等，不会多开）
  python colab_keepalive.py stop     # 停止后台保活
  python colab_keepalive.py status   # 进程状态 + 最近日志 + 实时 colab 状态
  python colab_keepalive.py now      # 立即跑一轮保活（不影响循环）
  python colab_keepalive.py loop     # 前台跑循环（调试用）
  python colab_keepalive.py config   # 打印当前生效配置（含代理解析）
"""
import contextlib
import io
import base64
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

def _resolve_work_dirs():
    env_work = (os.environ.get("QWEN4_WORK_DIR") or "").strip()
    env_prov = (os.environ.get("QWEN4_PROVISIONER_DIR") or "").strip()
    if env_work:
        wd = Path(env_work).expanduser().resolve()
        if env_prov:
            pd = Path(env_prov).expanduser().resolve()
        elif getattr(sys, "frozen", False):
            try:
                from app.paths import ensure_user_data_seeded, provisioner_dir
                ensure_user_data_seeded()
                pd = provisioner_dir()
            except Exception:
                pd = wd.parent / "provisioner"
        else:
            pd = wd.parent / "colab-gpu-provisioner"
        return wd, pd
    if getattr(sys, "frozen", False):
        try:
            from app.paths import ensure_user_data_seeded, keepalive_dir, provisioner_dir
            ensure_user_data_seeded()
            return keepalive_dir(), provisioner_dir()
        except Exception:
            if sys.platform == "darwin":
                base = Path.home() / "Library" / "Application Support" / "Qwen4Console"
            elif os.name == "nt":
                base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Qwen4Console"
            else:
                xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
                base = (Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")) / "Qwen4Console"
            return base / "keepalive", base / "provisioner"
    here = Path(__file__).resolve().parent
    return here, here.parent / "colab-gpu-provisioner"


HERE, PROVISIONER_DIR = _resolve_work_dirs()
HERE.mkdir(parents=True, exist_ok=True)
SELF = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else Path(__file__).resolve()
LOG_FILE = HERE / "colab_keepalive.log"
PID_FILE = HERE / "colab_keepalive.pid"
STREAM_PID = HERE / "colab_stream.pid"   # 持久保活流进程号（v2.4）
STREAM_LOG = HERE / "colab_stream.log"   # 保活流 stderr 日志（v2.9 便于排查断流）
STOP_FILE = HERE / "colab_keepalive.STOP"  # 手动停止标记（存在时自动守护不再拉起）
CONFIG_FILE = HERE / "colab_config.json"
GPU_CACHE = HERE / "gpu_types_cache.json"   # 抢占 start 时刷新的服务端 GPU 型号缓存
ACCOUNT_CACHE = HERE / "colab_account_cache.json"  # 当前 Colab 账号邮箱、余额与可用 GPU 缓存

WATCHDOG_TASK = "Qwen4ColabKeepaliveWatchdog"
WATCHDOG_INTERVAL_MIN = 2
DEF_IDLE_RESTART_ROUNDS = 3  # 挂流后连续 N 轮真实仍 IDLE 则自动 restart-kernel 自愈（0=关闭）

DEFAULT_COLAB_EXE = Path.home() / ".local" / "bin" / ("colab.exe" if os.name == "nt" else "colab")

DEF_SESSION = "auto-g4"
DEF_BASE_URL = ""
DEF_API_KEY = ""
DEF_MODEL = "Qwen4-35B-A3B-Uncensored"
DEF_MIN_INTERVAL = 300
DEF_MAX_INTERVAL = 480
DEF_VPS_PROXY = ""
PROXY_PROBE_HOST = "colab.research.google.com"
PROXY_PROBE_PORT = 443
PROXY_PROBE_TIMEOUT = 4

DEF_COLAB_AUTH = "oauth2"      # colab CLI --auth 方式；colab_auth 配置可换账号
DEF_STREAM_CMD = (
    "import time\n"
    "while True:\n"
    "    print('[keepalive]', time.strftime('%H:%M:%S', time.gmtime()), flush=True)\n"
    "    time.sleep(30)\n"
)
                            # v2.10 持久保活流：原生 Python 每 30s flush 一行 iopub 心跳，
                            # 持续刷新 WS 帧与远端 Jupyter last_activity，防代理踢断与幽灵连接误判

STATUS_TIMEOUT = 45         # colab status 本地硬超时（秒）
STREAM_SETTLE = 8           # 挂流后静置秒数，再查状态确认内核转 BUSY
HTTP_TIMEOUT = 90           # hello 请求超时（秒）


def say(msg):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def probe_direct(host=PROXY_PROBE_HOST, port=PROXY_PROBE_PORT,
                 timeout=PROXY_PROBE_TIMEOUT):
    """直连探测（不经任何代理）：Google 443 是否可达。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def system_proxy_url():
    """注册表/环境里的系统代理（Verge 系统代理模式会写入），
    形如 http://127.0.0.1:17898；没有则返回空串。"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return ""
    for k in ("https", "http"):
        v = (proxies.get(k) or "").strip()
        if v:
            if not v.startswith(("http://", "https://", "socks5", "socks4")):
                v = "http://" + v
            return v
    return ""


def probe_url_proxy(url, timeout=PROXY_PROBE_TIMEOUT):
    """TCP 连通性探测代理的 host:port（确认系统代理真的活着）。"""
    try:
        from urllib.parse import urlparse
        u = urlparse(url if "//" in url else "//" + url)
        host = u.hostname
        port = u.port or (443 if u.scheme == "https" else 80)
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def resolve_proxy_env(mode, vps_proxy):
    """返回 (proxy_env, 描述)。mode: auto / 显式URL / 空串=强制直连。

    auto 三分支：系统代理(活) -> 直连(通) -> VPS 代理注入。
    """
    if mode == "auto":
        sp = system_proxy_url()
        if sp and probe_url_proxy(sp):
            return {}, "系统代理(%s)" % sp
        if probe_direct():
            return {}, "直连"
        if vps_proxy:
            return ({"HTTP_PROXY": vps_proxy, "HTTPS_PROXY": vps_proxy},
                    "VPS代理 " + vps_proxy)
        return {}, "直连(系统代理/直连探测均失败，且未配置 vps_proxy_url)"
    if mode:
        return {"HTTP_PROXY": mode, "HTTPS_PROXY": mode}, mode
    return {}, "直连(配置强制)"


def _common_colab_exe_candidates():
    """Return platform-specific default candidate paths for the `colab` CLI executable."""
    cands = [DEFAULT_COLAB_EXE]
    if os.name == "nt":
        uv_tool_dir = (os.environ.get("UV_TOOL_DIR") or "").strip()
        if uv_tool_dir:
            cands.append(Path(uv_tool_dir).expanduser() / "google-colab-cli" / "Scripts" / "colab.exe")
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            base = (os.environ.get(env_key) or "").strip()
            if base:
                cands.append(Path(base) / "uv" / "tools" / "google-colab-cli" / "Scripts" / "colab.exe")
        cands.append(Path.home() / "pipx" / "venvs" / "google-colab-cli" / "Scripts" / "colab.exe")
    else:
        cands.extend([
            Path("/opt/homebrew/bin/colab"),
            Path("/usr/local/bin/colab"),
            Path.home() / ".pyenv" / "shims" / "colab",
            Path.home() / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "bin" / "colab",
            Path.home() / ".local" / "pipx" / "venvs" / "google-colab-cli" / "bin" / "colab",
        ])
    return cands


def normalize_colab_exe_path(raw):
    """Normalize a user-configured `colab_exe` value to an actual executable file path.

    Handles common Windows/macOS/Linux pitfalls:
    - Strips accidental surrounding single/double quotes (e.g. Explorer 'Copy as path').
    - Expands `~`.
    - If pointed at a directory (e.g. `...\\Scripts` or `...\\.local\\bin`), resolves
      `colab.exe` / `colab` inside it (or `Scripts/colab.exe`, `bin/colab`); never returns a directory!
    - On Windows, prefers sibling `colab.exe` when pointed at extensionless `colab` script.
    - Resolves bare command names (like `colab`) via `shutil.which`.
    Returns empty string if no valid executable file can be resolved.
    """
    s = str(raw or "").strip()
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if not s:
        return ""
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
        return ""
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
    return ""


def load_config():
    cfg = {}
    try:
        if CONFIG_FILE.exists():
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        cfg = {}

    raw_prov = str(cfg.get("provisioner_dir") or "").strip()
    if raw_prov:
        prov_dir = Path(raw_prov).expanduser()
        if not prov_dir.is_absolute():
            prov_dir = (HERE / prov_dir).resolve()
    else:
        prov_dir = PROVISIONER_DIR

    raw_pstate = str(cfg.get("provisioner_state_dir") or "").strip()
    if raw_pstate:
        prov_state_dir = Path(raw_pstate).expanduser()
        if not prov_state_dir.is_absolute():
            prov_state_dir = (HERE / prov_state_dir).resolve()
    else:
        prov_state_dir = prov_dir / "state"

    session = cfg.get("session")
    session_src = "colab_config.json" if session else ""
    if not session:
        try:
            sj = json.loads((prov_state_dir / "success.json")
                            .read_text(encoding="utf-8"))
            session = sj["session"]["name"]
            session_src = "state/success.json"
        except (OSError, ValueError, KeyError, TypeError):
            session, session_src = DEF_SESSION, "内置默认"

    raw_gw = cfg.get("gateway_enabled")
    if raw_gw is None:
        gateway_enabled = bool(str(cfg.get("sg_fixed_url") or cfg.get("sg_tunnel_host") or "").strip())
    elif isinstance(raw_gw, bool):
        gateway_enabled = raw_gw
    else:
        gateway_enabled = str(raw_gw).strip().lower() not in ("0", "false", "no", "off", "")

    deploy_data = {}
    try:
        deploy_data = json.loads((prov_state_dir / "deploy_result.json").read_text(encoding="utf-8-sig"))
        if not isinstance(deploy_data, dict):
            deploy_data = {}
    except (OSError, ValueError):
        deploy_data = {}

    if gateway_enabled:
        base = cfg.get("sg_openai_base_url") or (
            str(cfg.get("sg_fixed_url")).rstrip("/") + "/v1" if cfg.get("sg_fixed_url") else ""
        )
        base = base or deploy_data.get("sg_openai_base_url") or deploy_data.get("openai_base_url") or ""
    else:
        # 单机直连模式：优先使用 deploy_result.json 中的 Cloudflare 公网直连地址
        cf_url = str(deploy_data.get("cloudflare_url") or "").strip().rstrip("/")
        base = (
            str(deploy_data.get("openai_base_url") or "").strip()
            or (f"{cf_url}/v1" if cf_url else "")
            or str(cfg.get("sg_openai_base_url") or "").strip()
        )
    key = str(cfg.get("api_key") or deploy_data.get("api_key") or DEF_API_KEY).strip()
    model = str(cfg.get("model") or deploy_data.get("model_alias") or DEF_MODEL).strip()
    base = (base or DEF_BASE_URL).rstrip("/")

    # v2.5/v2.11: 配置里的 colab_exe 去除引号/校验为真实可执行文件（若误填目录自动补全 colab.exe），
    # 失效时自动回退：内置/常见工具路径 -> PATH 里的 colab -> 裸 "colab"（运行时报错可见）
    colab_cfg = normalize_colab_exe_path(cfg.get("colab_exe"))
    if not colab_cfg:
        found_colab = next((str(p) for p in _common_colab_exe_candidates() if p.is_file()), "")
        colab_exe = found_colab or normalize_colab_exe_path(shutil.which("colab")) or "colab"
    else:
        colab_exe = colab_cfg
    try:
        mn = int(cfg.get("min_interval", DEF_MIN_INTERVAL))
        mx = int(cfg.get("max_interval", DEF_MAX_INTERVAL))
    except (TypeError, ValueError):
        mn, mx = DEF_MIN_INTERVAL, DEF_MAX_INTERVAL
    if mx < mn:
        mn, mx = mx, mn

    proxy_mode = cfg.get("colab_proxy", "auto")
    if not isinstance(proxy_mode, str):
        proxy_mode = "auto"
    proxy_mode = proxy_mode.strip()
    vps_proxy = str(cfg.get("vps_proxy_url") or DEF_VPS_PROXY).strip()
    proxy_env, proxy_desc = resolve_proxy_env(proxy_mode, vps_proxy)
    provision = cfg.get("provision")
    if not isinstance(provision, dict):
        provision = {}

    try:
        idle_restart = int(cfg.get("idle_restart_rounds", DEF_IDLE_RESTART_ROUNDS))
    except (TypeError, ValueError):
        idle_restart = DEF_IDLE_RESTART_ROUNDS
    if idle_restart < 0:
        idle_restart = 0

    colab_home = str(cfg.get("colab_home") or "").strip()
    colab_creds_file = str(cfg.get("colab_credentials_file") or "").strip()
    default_auth = "adc" if colab_creds_file else DEF_COLAB_AUTH
    eff_auth = str(cfg.get("colab_auth") or default_auth).strip() or default_auth
    if colab_creds_file and eff_auth == "oauth2":
        eff_auth = "adc"

    return {
        "session": session,
        "session_src": session_src,
        "gateway_enabled": gateway_enabled,
        "colab_account": str(cfg.get("colab_account") or "").strip(),
        "colab_home": colab_home,
        "colab_credentials_file": colab_creds_file,
        "node_label": str(cfg.get("node_label") or "").strip(),
        "base_url": base,
        "api_key": key,
        "model": model,
        "colab_exe": colab_exe,
        "colab_auth": eff_auth,
        "stream_cmd": (str(cfg.get("keepalive_stream_cmd")
                         or DEF_STREAM_CMD)),
        "min_interval": mn,
        "max_interval": mx,
        "idle_restart_rounds": idle_restart,
        "provisioner_dir": str(prov_dir),
        "provisioner_state_dir": str(prov_state_dir),
        "proxy_mode": proxy_mode,
        "vps_proxy": vps_proxy,
        "proxy_desc": proxy_desc,
        "proxy_env": proxy_env,
        "provision": provision,
    }


def _no_window_kwargs():
    """Windows 下彻底隐藏子进程控制台黑窗（POSIX 返回空字典）。"""
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        return {
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
            "startupinfo": si,
        }
    return {}


def colab_subprocess_env(cfg):
    """Build isolated subprocess environment for colab CLI / venv Python calls.
    Supports per-account isolated USERPROFILE/HOME and GOOGLE_APPLICATION_CREDENTIALS
    without mutating the parent console process environment."""
    env = os.environ.copy()
    env.update(cfg.get("proxy_env") or {})
    colab_home = str(cfg.get("colab_home") or "").strip()
    if colab_home:
        try:
            Path(colab_home).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        env["USERPROFILE"] = colab_home
        env["HOME"] = colab_home
    cred_file = str(cfg.get("colab_credentials_file") or "").strip()
    if cred_file:
        env["GOOGLE_APPLICATION_CREDENTIALS"] = cred_file
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def colab_sessions_json_path(cfg=None):
    colab_home = str((cfg or {}).get("colab_home") or "").strip()
    if colab_home:
        return Path(colab_home) / ".config" / "colab-cli" / "sessions.json"
    return COLAB_SESSIONS_JSON


def run_colab(args, cfg, stdin_text=None, timeout=STATUS_TIMEOUT):
    """跑一条 colab CLI，返回 (returncode, 合并输出文本)。"""
    cmd = [cfg["colab_exe"]] + base_args(cfg) + args
    env = colab_subprocess_env(cfg)
    kw = {"capture_output": True, "text": True, "encoding": "utf-8",
          "errors": "replace", "timeout": timeout, "env": env}
    kw.update(_no_window_kwargs())
    if stdin_text is not None:
        kw["input"] = stdin_text
    else:
        kw["stdin"] = subprocess.DEVNULL
    try:
        p = subprocess.run(cmd, **kw)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        return p.returncode, out
    except subprocess.TimeoutExpired:
        return -1, "(本地超时 %ss)" % timeout
    except OSError as e:
        return -2, "%s: %s" % (type(e).__name__, e)


COLAB_SESSIONS_JSON = Path.home() / ".config" / "colab-cli" / "sessions.json"


REQUIRED_COLAB_SCOPE = "https://www.googleapis.com/auth/colaboratory"

_AUTH_ERR_HINT_RE = re.compile(
    r"(?:http\s*(?:error\s*)?401\b|\b401\s+(?:unauthorized|client\s+error)\b|"
    r"ccu-info\s+http\s+40[13]\b|invalid_grant|unauthorized_client|"
    r"token\s+has\s+been\s+expired\s+or\s+revoked|refresherror)",
    re.IGNORECASE,
)

_HARD_AUTH_ERR_RE = re.compile(
    r"(?:http\s*(?:error\s*)?401\b|\b401\s+(?:unauthorized|client\s+error)\b|"
    r"ccu-info\s+http\s+40[13]\b|invalid_grant|unauthorized_client|"
    r"token\s+has\s+been\s+expired\s+or\s+revoked)",
    re.IGNORECASE,
)

_NETWORK_ERR_HINT_RE = re.compile(
    r"(?:connectionreseterror|connectionabortederror|connectionrefusederror|"
    r"connecttimeouterror|readtimeouterror|newconnectionerror|transporterror|"
    r"ssleoferror|sslerror|proxyerror|maxretryerror|max\s+retries\s+exceeded|"
    r"nameresolutionerror|getaddrinfo\s+failed|connection\s+aborted|"
    r"remotedisconnected|timed\s+out|winerror\s+100(?:5[0-4]|6[01]))",
    re.IGNORECASE,
)


def inspect_credentials_scopes(raw_creds):
    """Return list of missing required Colab OAuth scope short names when scopes metadata is present."""
    if not isinstance(raw_creds, dict):
        return []
    scopes = raw_creds.get("scopes")
    if not isinstance(scopes, list) or not scopes:
        return []
    clean = {str(s).strip() for s in scopes if str(s).strip()}
    if not clean:
        return []
    missing = []
    if REQUIRED_COLAB_SCOPE not in clean:
        missing.append("colaboratory")
    return missing


def inspect_credentials_file_scopes(cred_path):
    """Safely inspect scopes stored in an authorized_user credentials JSON file."""
    p_str = str(cred_path or "").strip()
    if not p_str:
        return []
    try:
        p = Path(p_str)
        if not p.exists():
            return []
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        return inspect_credentials_scopes(raw)
    except (OSError, ValueError):
        return []


def _classify_auth_status(http_status, error_text):
    if http_status == 200:
        return "ok"
    if http_status in (401, 403):
        return "unauthorized"
    err_s = str(error_text or "")
    if err_s:
        if _HARD_AUTH_ERR_RE.search(err_s):
            return "unauthorized"
        if _NETWORK_ERR_HINT_RE.search(err_s):
            return "network_error"
        if _AUTH_ERR_HINT_RE.search(err_s):
            return "unauthorized"
        return "error"
    return ""


def _build_scope_or_auth_warning(missing_scopes, acct_info):
    missing = list(missing_scopes or [])
    auth_st = str((acct_info or {}).get("auth_status") or "").strip().lower()
    http_st = (acct_info or {}).get("http_status")
    if missing:
        return (
            "警告：该授权令牌缺少 Google Colab (colaboratory) 权限，可能触发 HTTP 401 导致无法抢占或查询余额。"
            "请重新生成授权链接并在 Google 授权页勾选全部权限复选框。"
        )
    if auth_st == "unauthorized" or http_st in (401, 403):
        return (
            f"警告：Colab 后端返回 HTTP {http_st or 401} 未授权，当前账号可能无法正常抢占。"
            "请确认已在 Google 授权页勾选全部权限，并在浏览器打开 colab.research.google.com 检查账号状态。"
        )
    return ""


_REFRESH_AUTH_USER_SNIPPET = (
    "def _refresh_authorized_user(raw_c):\n"
    "    raw_clean = dict(raw_c)\n"
    "    raw_clean.pop('quota_project_id', None)\n"
    "    creds = Credentials.from_authorized_user_info(raw_clean)\n"
    "    try:\n"
    "        creds.refresh(Request())\n"
    "        return creds\n"
    "    except Exception as exc:\n"
    "        if 'invalid_scope' in str(exc).lower() and raw_clean.get('scopes'):\n"
    "            raw_no_scopes = dict(raw_clean)\n"
    "            raw_no_scopes.pop('scopes', None)\n"
    "            creds2 = Credentials.from_authorized_user_info(raw_no_scopes)\n"
    "            creds2.refresh(Request())\n"
    "            return creds2\n"
    "        raise\n"
)


def detect_colab_account(cfg, force_refresh=False, ttl_s=600, cache_path=None):
    """Query current authenticated Colab Google account email, CCU balance & eligible GPUs.
    Supports both isolated per-account ADC credentials (`colab_credentials_file`) and
    default OS keyring OAuth2 credentials."""
    now = time.time()
    override_acct = str(cfg.get("colab_account") or "").strip()
    cred_file = str(cfg.get("colab_credentials_file") or "").strip()
    missing_scopes = inspect_credentials_file_scopes(cred_file)
    cpath = Path(cache_path) if cache_path else ACCOUNT_CACHE
    prev_cached = None
    if cpath.exists():
        try:
            cached = json.loads(cpath.read_text(encoding="utf-8-sig"))
            if isinstance(cached, dict):
                prev_cached = cached
                cached_auth_err = (
                    cached.get("auth_status") == "unauthorized"
                    or cached.get("http_status") in (401, 403)
                    or (
                        not _NETWORK_ERR_HINT_RE.search(str(cached.get("error") or ""))
                        and bool(_AUTH_ERR_HINT_RE.search(str(cached.get("error") or "")))
                    )
                )
                eff_ttl = (
                    min(ttl_s, 30)
                    if (cached.get("balance_cu") is None or cached_auth_err or cached.get("balance_stale"))
                    else ttl_s
                )
                last_check = float(cached.get("checked_at") or cached.get("fetched_at") or 0.0)
                if not force_refresh and (now - last_check) < eff_ttl:
                    out_cached = dict(cached)
                    if override_acct and not out_cached.get("email"):
                        out_cached["email"] = override_acct
                    if missing_scopes and not out_cached.get("missing_scopes"):
                        out_cached["missing_scopes"] = list(missing_scopes)
                    elif not out_cached.get("missing_scopes"):
                        out_cached["missing_scopes"] = []
                    if not out_cached.get("auth_status"):
                        out_cached["auth_status"] = (
                            "unauthorized"
                            if cached_auth_err
                            else ("ok" if out_cached.get("balance_cu") is not None else "")
                        )
                    return out_cached
        except (OSError, ValueError):
            pass

    py_exe = _sibling_venv_python(cfg)
    result = {
        "email": override_acct,
        "balance_cu": None,
        "consumption_rate_hourly": None,
        "eligible_gpus": [],
        "ineligible_gpus": [],
        "fetched_at": round(now, 1),
        "checked_at": round(now, 1),
        "error": "",
        "http_status": None,
        "auth_status": "",
        "missing_scopes": list(missing_scopes),
        "balance_stale": False,
    }
    if not py_exe:
        return result

    snippet = (
        "import json, os\n"
        "from colab_cli import auth as ca\n"
        "from google.oauth2.credentials import Credentials\n"
        "from google.auth.transport.requests import Request, AuthorizedSession\n"
        + _REFRESH_AUTH_USER_SNIPPET +
        "cred_path = (os.environ.get('GOOGLE_APPLICATION_CREDENTIALS') or '').strip()\n"
        "if cred_path and os.path.exists(cred_path):\n"
        "    raw_c = json.load(open(cred_path, encoding='utf-8-sig'))\n"
        "    creds = _refresh_authorized_user(raw_c)\n"
        "    sess = AuthorizedSession(creds)\n"
        "else:\n"
        "    sess = ca.get_credentials()\n"
        "out = {'email': '', 'balance_cu': None, 'consumption_rate_hourly': None, 'eligible_gpus': [], 'ineligible_gpus': [], 'http_status': None, 'error': ''}\n"
        "try:\n"
        "    u = sess.get('https://www.googleapis.com/oauth2/v2/userinfo', timeout=10).json()\n"
        "    out['email'] = str(u.get('email') or '').strip()\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    r = sess.get('https://colab.research.google.com/tun/m/ccu-info?authuser=0',\n"
        "                 headers={'Accept': 'application/json', 'X-Colab-Client-Agent': 'colab-cli'}, timeout=10)\n"
        "    out['http_status'] = int(r.status_code)\n"
        "    if r.status_code != 200:\n"
        "        out['error'] = f'ccu-info HTTP {r.status_code}'\n"
        "    else:\n"
        "        txt = r.text\n"
        "        if txt.startswith(\")]}'\"):\n"
        "            txt = txt.split('\\n', 1)[1] if '\\n' in txt else txt[4:]\n"
        "        d = json.loads(txt)\n"
        "        if 'currentBalance' in d:\n"
        "            out['balance_cu'] = round(float(d['currentBalance']), 2)\n"
        "        if 'consumptionRateHourly' in d:\n"
        "            out['consumption_rate_hourly'] = round(float(d['consumptionRateHourly']), 2)\n"
        "        out['eligible_gpus'] = list(d.get('eligibleGpus') or [])\n"
        "        out['ineligible_gpus'] = list(d.get('ineligibleGpus') or [])\n"
        "except Exception as exc:\n"
        "    out['error'] = f'ccu-info: {type(exc).__name__}: {exc}'\n"
        "print(json.dumps(out, ensure_ascii=False))\n"
    )
    env = colab_subprocess_env(cfg)
    try:
        p = subprocess.run(
            [py_exe, "-c", snippet],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            env=env,
            **_no_window_kwargs(),
        )
        if p.returncode == 0 and (p.stdout or "").strip():
            parsed = json.loads(p.stdout.strip().splitlines()[-1])
            if isinstance(parsed, dict):
                result.update(parsed)
                if override_acct and not result.get("email"):
                    result["email"] = override_acct
        else:
            err_lines = [ln.strip() for ln in ((p.stderr or "") + "\n" + (p.stdout or "")).splitlines() if ln.strip()]
            result["error"] = (err_lines[-1] if err_lines else f"exit code {p.returncode}")[:240]
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"

    result["missing_scopes"] = list(missing_scopes)
    result["auth_status"] = _classify_auth_status(result.get("http_status"), result.get("error"))
    if result.get("balance_cu") is not None and not result.get("auth_status"):
        result["auth_status"] = "ok"

    final_out = result
    if result.get("balance_cu") is None and prev_cached and prev_cached.get("balance_cu") is not None:
        fallback = dict(prev_cached)
        if override_acct and not fallback.get("email"):
            fallback["email"] = override_acct
        fallback["error"] = result.get("error") or ""
        fallback["http_status"] = result.get("http_status")
        fallback["auth_status"] = result.get("auth_status") or ""
        fallback["missing_scopes"] = list(missing_scopes)
        fallback["checked_at"] = round(now, 1)
        fallback["balance_stale"] = True
        final_out = fallback

    if final_out.get("balance_cu") is not None or final_out.get("auth_status") == "unauthorized" or not (
        prev_cached and prev_cached.get("balance_cu") is not None
    ):
        try:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps(final_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
    return final_out


PORTABLE_TOKEN_PREFIX = "qwen4-auth-v1:"


def normalize_authorized_user_creds(raw_creds):
    """Normalize a Google OAuth2 authorized_user credential dict (without quota_project_id)."""
    if not isinstance(raw_creds, dict):
        return None
    rt = str(raw_creds.get("refresh_token") or "").strip()
    cid = str(raw_creds.get("client_id") or "").strip()
    csec = str(raw_creds.get("client_secret") or "").strip()
    if not (rt and cid and csec):
        return None
    out = {
        "type": "authorized_user",
        "client_id": cid,
        "client_secret": csec,
        "refresh_token": rt,
    }
    scopes = raw_creds.get("scopes")
    if isinstance(scopes, list) and scopes:
        out["scopes"] = [str(s).strip() for s in scopes if str(s).strip()]
    return out


def encode_portable_token(creds_dict):
    """Encode an authorized_user credentials dict into a single-line cross-device reusable token."""
    norm = normalize_authorized_user_creds(creds_dict)
    if not norm:
        raise ValueError("凭证缺少 refresh_token / client_id / client_secret，无法生成跨设备令牌")
    raw = json.dumps(norm, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return PORTABLE_TOKEN_PREFIX + b64


def decode_portable_token(raw_input):
    """Try to parse a cross-device reusable token (`qwen4-auth-v1:...` or raw authorized_user JSON).
    Returns normalized credentials dict, or None if input is not a portable token."""
    s = str(raw_input or "").strip().strip('"').strip("'").strip()
    if not s:
        return None
    if s.startswith(PORTABLE_TOKEN_PREFIX):
        b64 = s[len(PORTABLE_TOKEN_PREFIX):].strip()
        pad = "=" * ((4 - len(b64) % 4) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"跨设备同步令牌格式损坏，请重新复制完整令牌: {exc}")
        norm = normalize_authorized_user_creds(data)
        if not norm:
            raise ValueError("跨设备同步令牌缺少必需字段 (refresh_token/client_id/client_secret)")
        return norm
    if s.startswith("{") and s.endswith("}"):
        try:
            data = json.loads(s)
        except Exception as exc:
            raise ValueError(f"JSON 凭证解析失败: {exc}")
        norm = normalize_authorized_user_creds(data)
        if not norm:
            raise ValueError("JSON 凭证缺少 refresh_token / client_id / client_secret")
        return norm
    return None


def extract_oauth_code(raw_input):
    """Extract OAuth2 authorization code from raw pasted code or callback URL."""
    s = str(raw_input or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    if "code=" in s:
        try:
            from urllib.parse import parse_qs, urlsplit

            qs = parse_qs(urlsplit(s).query if "://" in s else s.lstrip("?"))
            if qs.get("code"):
                return str(qs["code"][0]).strip()
        except Exception:
            pass
    return s.split()[0].strip()


def _run_venv_json_helper(cfg, snippet, stdin_obj=None, timeout=30):
    py_exe = _sibling_venv_python(cfg)
    if not py_exe:
        return False, "未找到 google-colab-cli 虚拟环境 Python，请先安装 google-colab-cli 并在设置中指定 colab_exe 路径。"
    env = os.environ.copy()
    env.update(cfg.get("proxy_env") or {})
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    stdin_data = json.dumps(stdin_obj, ensure_ascii=False).encode("utf-8") if stdin_obj is not None else None
    try:
        p = subprocess.run(
            [py_exe, "-c", snippet],
            input=stdin_data,
            stdin=None if stdin_data is not None else subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=env,
            **_no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, f"请求 Google OAuth 超时 ({timeout}s)，请检查代理连接后重试。"
    except OSError as exc:
        return False, f"调用 colab 虚拟环境失败: {exc}"

    def _dec(b):
        if not b:
            return ""
        for enc in ("utf-8", "gbk", "cp936"):
            try:
                return b.decode(enc)
            except UnicodeDecodeError:
                continue
        return b.decode("utf-8", errors="replace")

    out = _dec(p.stdout).strip()
    err = _dec(p.stderr).strip()
    if p.returncode != 0:
        msg = (err or out or f"rc={p.returncode}").strip()
        return False, msg[-400:]
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return True, json.loads(line)
            except ValueError:
                pass
    return False, (err or out or "未返回有效 JSON 结果")[-300:]


def oauth_generate_auth_url(cfg):
    """Generate a Google Colab OAuth2 authorization URL and PKCE code_verifier."""
    snippet = (
        "import json, os\n"
        "from importlib import resources\n"
        "from google_auth_oauthlib.flow import InstalledAppFlow\n"
        "from colab_cli import auth as ca\n"
        "cfg_path = os.path.expanduser('~/.colab-cli-oauth-config.json')\n"
        "if os.path.exists(cfg_path):\n"
        "    client_cfg = json.load(open(cfg_path, encoding='utf-8'))\n"
        "else:\n"
        "    client_cfg = json.loads(resources.files('colab_cli').joinpath('oauth_config.json').read_text(encoding='utf-8'))\n"
        "flow = InstalledAppFlow.from_client_config(client_cfg, ca.PUBLIC_SCOPES)\n"
        "flow.redirect_uri = ca.REMOTE_REDIRECT_URI\n"
        "auth_url, _ = flow.authorization_url(prompt='consent', token_usage='remote')\n"
        "print(json.dumps({'auth_url': auth_url, 'code_verifier': getattr(flow, 'code_verifier', '') or '', 'redirect_uri': flow.redirect_uri}, ensure_ascii=False))\n"
    )
    ok, data = _run_venv_json_helper(cfg, snippet, timeout=25)
    if not ok:
        return {"ok": False, "error": str(data)}
    return {"ok": True, **data}


def oauth_exchange_code_to_creds(cfg, raw_code, code_verifier="", save_keyring=False):
    """Exchange pasted OAuth2 authorization code for portable authorized_user credentials
    and immediately validate email + CU balance + eligible GPUs."""
    code = extract_oauth_code(raw_code)
    if not code:
        return {"ok": False, "error": "授权码不能为空，请粘贴 Google 返回的授权码或跨设备同步令牌。"}
    snippet = (
        "import json, os, sys\n"
        "from importlib import resources\n"
        "from google_auth_oauthlib.flow import InstalledAppFlow\n"
        "from google.auth.transport.requests import AuthorizedSession\n"
        "from colab_cli import auth as ca\n"
        "inp = json.loads(sys.stdin.read())\n"
        "code = inp['code']\n"
        "verifier = inp.get('code_verifier') or ''\n"
        "save_kr = bool(inp.get('save_keyring'))\n"
        "cfg_path = os.path.expanduser('~/.colab-cli-oauth-config.json')\n"
        "if os.path.exists(cfg_path):\n"
        "    client_cfg = json.load(open(cfg_path, encoding='utf-8'))\n"
        "else:\n"
        "    client_cfg = json.loads(resources.files('colab_cli').joinpath('oauth_config.json').read_text(encoding='utf-8'))\n"
        "flow = InstalledAppFlow.from_client_config(client_cfg, ca.PUBLIC_SCOPES, autogenerate_code_verifier=False)\n"
        "flow.redirect_uri = ca.REMOTE_REDIRECT_URI\n"
        "if verifier:\n"
        "    flow.code_verifier = verifier\n"
        "flow.oauth2session.scope = None\n"
        "token = flow.fetch_token(code=code)\n"
        "flow.oauth2session.scope = token.get('scope')\n"
        "creds = flow.credentials\n"
        "creds_json_str = creds.to_json()\n"
        "if save_kr:\n"
        "    ca._save_token_to_keyring(creds_json_str)\n"
        "    ca._remove_legacy_token()\n"
        "sess = AuthorizedSession(creds)\n"
        "acct = {'email': '', 'balance_cu': None, 'consumption_rate_hourly': None, 'eligible_gpus': [], 'ineligible_gpus': [], 'http_status': None, 'error': ''}\n"
        "try:\n"
        "    u = sess.get('https://www.googleapis.com/oauth2/v2/userinfo', timeout=12).json()\n"
        "    acct['email'] = str(u.get('email') or '').strip()\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    r = sess.get('https://colab.research.google.com/tun/m/ccu-info?authuser=0',\n"
        "                 headers={'Accept': 'application/json', 'X-Colab-Client-Agent': 'colab-cli'}, timeout=12)\n"
        "    acct['http_status'] = int(r.status_code)\n"
        "    if r.status_code != 200:\n"
        "        acct['error'] = f'ccu-info HTTP {r.status_code}'\n"
        "    else:\n"
        "        txt = r.text\n"
        "        if txt.startswith(\")]}'\"):\n"
        "            txt = txt.split('\\n', 1)[1] if '\\n' in txt else txt[4:]\n"
        "        d = json.loads(txt)\n"
        "        if 'currentBalance' in d:\n"
        "            acct['balance_cu'] = round(float(d['currentBalance']), 2)\n"
        "        if 'consumptionRateHourly' in d:\n"
        "            acct['consumption_rate_hourly'] = round(float(d['consumptionRateHourly']), 2)\n"
        "        acct['eligible_gpus'] = list(d.get('eligibleGpus') or [])\n"
        "        acct['ineligible_gpus'] = list(d.get('ineligibleGpus') or [])\n"
        "except Exception as exc:\n"
        "    acct['error'] = f'ccu-info: {type(exc).__name__}: {exc}'\n"
        "print(json.dumps({'credentials': json.loads(creds_json_str), 'account': acct}, ensure_ascii=False))\n"
    )
    ok, data = _run_venv_json_helper(
        cfg,
        snippet,
        stdin_obj={"code": code, "code_verifier": str(code_verifier or ""), "save_keyring": bool(save_keyring)},
        timeout=35,
    )
    if not ok:
        return {"ok": False, "error": f"授权码交换失败: {data}"}
    norm = normalize_authorized_user_creds(data.get("credentials"))
    if not norm:
        return {"ok": False, "error": "Google 未返回 refresh_token，请重新生成链接并确认同意全部权限。"}
    now_ts = round(time.time(), 1)
    missing_scopes = inspect_credentials_scopes(norm)
    acct = data.get("account") if isinstance(data.get("account"), dict) else {}
    acct["fetched_at"] = now_ts
    acct["checked_at"] = now_ts
    acct["missing_scopes"] = missing_scopes
    acct["auth_status"] = _classify_auth_status(acct.get("http_status"), acct.get("error"))
    acct["balance_stale"] = False
    warning = _build_scope_or_auth_warning(missing_scopes, acct)
    return {
        "ok": True,
        "credentials": norm,
        "account": acct,
        "portable_token": encode_portable_token(norm),
        "missing_scopes": missing_scopes,
        "warning": warning,
    }


def oauth_validate_credentials(cfg, creds_dict):
    """Validate an imported authorized_user credentials dict directly against Google userinfo & ccu-info."""
    norm = normalize_authorized_user_creds(creds_dict)
    if not norm:
        return {"ok": False, "error": "凭证无效：缺少 refresh_token / client_id / client_secret"}
    snippet = (
        "import json, sys\n"
        "from google.oauth2.credentials import Credentials\n"
        "from google.auth.transport.requests import Request, AuthorizedSession\n"
        + _REFRESH_AUTH_USER_SNIPPET +
        "raw_c = json.loads(sys.stdin.read())\n"
        "creds = _refresh_authorized_user(raw_c)\n"
        "sess = AuthorizedSession(creds)\n"
        "acct = {'email': '', 'balance_cu': None, 'consumption_rate_hourly': None, 'eligible_gpus': [], 'ineligible_gpus': [], 'http_status': None, 'error': ''}\n"
        "u_resp = sess.get('https://www.googleapis.com/oauth2/v2/userinfo', timeout=12)\n"
        "if u_resp.status_code == 200:\n"
        "    acct['email'] = str(u_resp.json().get('email') or '').strip()\n"
        "r = sess.get('https://colab.research.google.com/tun/m/ccu-info?authuser=0',\n"
        "             headers={'Accept': 'application/json', 'X-Colab-Client-Agent': 'colab-cli'}, timeout=12)\n"
        "acct['http_status'] = int(r.status_code)\n"
        "if r.status_code == 200:\n"
        "    txt = r.text\n"
        "    if txt.startswith(\")]}'\"):\n"
        "        txt = txt.split('\\n', 1)[1] if '\\n' in txt else txt[4:]\n"
        "    d = json.loads(txt)\n"
        "    if 'currentBalance' in d:\n"
        "        acct['balance_cu'] = round(float(d['currentBalance']), 2)\n"
        "    if 'consumptionRateHourly' in d:\n"
        "        acct['consumption_rate_hourly'] = round(float(d['consumptionRateHourly']), 2)\n"
        "    acct['eligible_gpus'] = list(d.get('eligibleGpus') or [])\n"
        "    acct['ineligible_gpus'] = list(d.get('ineligibleGpus') or [])\n"
        "else:\n"
        "    acct['error'] = f'ccu-info HTTP {r.status_code}'\n"
        "print(json.dumps({'account': acct}, ensure_ascii=False))\n"
    )
    ok, data = _run_venv_json_helper(cfg, snippet, stdin_obj=norm, timeout=30)
    if not ok:
        return {"ok": False, "error": f"同步令牌验证失败（可能已被 Google 撤销或代理不可达）: {data}"}
    now_ts = round(time.time(), 1)
    missing_scopes = inspect_credentials_scopes(norm)
    acct = data.get("account") if isinstance(data.get("account"), dict) else {}
    acct["fetched_at"] = now_ts
    acct["checked_at"] = now_ts
    acct["missing_scopes"] = missing_scopes
    acct["auth_status"] = _classify_auth_status(acct.get("http_status"), acct.get("error"))
    acct["balance_stale"] = False
    warning = _build_scope_or_auth_warning(missing_scopes, acct)
    return {
        "ok": True,
        "credentials": norm,
        "account": acct,
        "portable_token": encode_portable_token(norm),
        "missing_scopes": missing_scopes,
        "warning": warning,
    }


def oauth_read_keyring_credentials(cfg):
    """Read existing OS keyring OAuth2 token for seamless auto-migration into multi-account pool."""
    snippet = (
        "import json\n"
        "from colab_cli import auth as ca\n"
        "raw = ca._get_token_from_keyring()\n"
        "print(json.dumps({'credentials': json.loads(raw) if raw else None}, ensure_ascii=False))\n"
    )
    ok, data = _run_venv_json_helper(cfg, snippet, timeout=15)
    if not ok or not isinstance(data, dict):
        return None
    return normalize_authorized_user_creds(data.get("credentials"))


def oauth_exchange_code(cfg, raw_code, code_verifier=""):
    """Exchange pasted OAuth2 authorization code for credentials and persist into OS keyring."""
    res = oauth_exchange_code_to_creds(cfg, raw_code, code_verifier=code_verifier, save_keyring=True)
    if not res.get("ok"):
        return res
    try:
        ACCOUNT_CACHE.unlink(missing_ok=True)
    except OSError:
        pass
    acct = res.get("account") or detect_colab_account(cfg, force_refresh=True, ttl_s=0)
    return {"ok": True, "account": acct, "credentials": res.get("credentials"), "portable_token": res.get("portable_token", "")}


def oauth_logout(cfg):
    """Clear stored Google Colab OAuth2 token from OS keyring and local cache."""
    snippet = (
        "import json\n"
        "from colab_cli import auth as ca\n"
        "removed = ca.clear_oauth_token()\n"
        "print(json.dumps({'removed': bool(removed)}))\n"
    )
    ok, data = _run_venv_json_helper(cfg, snippet, timeout=25)
    try:
        ACCOUNT_CACHE.unlink(missing_ok=True)
    except OSError:
        pass
    if not ok:
        return {"ok": False, "error": str(data)}
    return {"ok": True, "removed": bool(data.get("removed"))}


def _sibling_venv_python(cfg):
    """返回 colab_exe 所属虚拟环境/解释器的 python 路径（含 colab_cli 依赖，跨 Windows/Linux）。

    兼容：
    1. Linux/macOS 脚本首行 shebang（uv / pipx / venv）；
    2. venv/conda 同目录 python(.exe)（`...\\Scripts\\colab.exe` 同级）；
    3. Windows 标准 Python / Conda 上一级 python.exe（`...\\Python312\\Scripts\\colab.exe` -> `...\\Python312\\python.exe`）；
    4. Windows `uv tool` / `pipx` 跳板可执行文件（`~/.local/bin/colab.exe` -> `%APPDATA%\\uv\\tools\\google-colab-cli\\Scripts\\python.exe`）。
    """
    raw_exe = str(cfg.get("colab_exe") or "").strip()
    if not raw_exe:
        return None
    exe = normalize_colab_exe_path(raw_exe) or raw_exe
    p = Path(exe).expanduser()
    if not p.exists():
        resolved = shutil.which(exe)
        if resolved:
            p = Path(resolved)
    # 1. Linux/macOS 脚本（uv/pipx/venv）首行 shebang 通常直接指向专属 venv python
    if os.name != "nt" and p.is_file():
        try:
            with open(p, "rb") as fh:
                first = fh.readline(512).decode("utf-8", errors="ignore").strip()
            if first.startswith("#!"):
                parts = first[2:].strip().split()
                if parts:
                    cand = Path(parts[0])
                    if cand.name == "env" and len(parts) >= 2:
                        w = shutil.which(parts[1])
                        if w:
                            return w
                    elif cand.is_file():
                        return str(cand)
        except OSError:
            pass
    # 2. 同目录及符号链接目标同目录查找 python.exe / python3 / python
    search_bases = [p]
    try:
        rp = p.resolve()
        if rp != p:
            search_bases.append(rp)
    except OSError:
        pass
    for base_p in search_bases:
        for name in ("python.exe", "python3", "python"):
            cand = base_p.with_name(name)
            if cand.is_file():
                return str(cand)
    # 3. Windows 标准 Python / Conda：`Python312\Scripts\colab.exe` -> `Python312\python.exe`
    for base_p in search_bases:
        if base_p.is_file() and base_p.parent.name.lower() in ("scripts", "bin"):
            for name in ("python.exe", "python3", "python"):
                cand = base_p.parent.parent / name
                if cand.is_file():
                    return str(cand)
    # 4. uv tool / pipx 跳板（例如 ~/.local/bin/colab.exe 同级无 python.exe）
    if p.is_file() and p.parent.name.lower() == "bin":
        tool_py_cands = []
        uv_tool_dir = (os.environ.get("UV_TOOL_DIR") or "").strip()
        if uv_tool_dir:
            ut = Path(uv_tool_dir).expanduser() / "google-colab-cli"
            tool_py_cands.extend([ut / "Scripts" / "python.exe", ut / "bin" / "python", ut / "bin" / "python3"])
        if os.name == "nt":
            for env_key in ("APPDATA", "LOCALAPPDATA"):
                base = (os.environ.get(env_key) or "").strip()
                if base:
                    tool_py_cands.append(Path(base) / "uv" / "tools" / "google-colab-cli" / "Scripts" / "python.exe")
            tool_py_cands.append(Path.home() / "pipx" / "venvs" / "google-colab-cli" / "Scripts" / "python.exe")
        else:
            tool_py_cands.extend([
                Path.home() / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "bin" / "python",
                Path.home() / ".local" / "pipx" / "venvs" / "google-colab-cli" / "bin" / "python",
            ])
        for cand in tool_py_cands:
            if cand.is_file():
                return str(cand)
    return None


def _http_get_kernel_json(url, kernel_id, token, cfg, timeout=15):
    """直接 GET Colab runtime proxy 的 /api/kernels/<id>，返回 (http_code, dict_or_str)。"""
    api_url = (
        "%s/api/kernels/%s?colab-runtime-proxy-token=%s"
        % (url.rstrip("/"), kernel_id, urllib.request.quote(token, safe=""))
    )
    req = urllib.request.Request(
        api_url,
        headers={
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
            "Accept": "application/json",
        },
        method="GET",
    )
    proxy_env = cfg.get("proxy_env") or {}
    if proxy_env.get("HTTPS_PROXY") or proxy_env.get("HTTP_PROXY"):
        p_url = proxy_env.get("HTTPS_PROXY") or proxy_env.get("HTTP_PROXY")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": p_url, "https": p_url})
        )
    else:
        opener = urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="ignore")[:200]
    except Exception as e:
        return 0, "%s: %s" % (type(e).__name__, e)


def _refresh_runtime_proxy_info(cfg, session_name):
    """通过 colab_cli 刷新该会话的 runtime proxy token 并回写 sessions.json。
    返回 (url, token, kernel_id) 或 None。"""
    py = _sibling_venv_python(cfg)
    if not py:
        return None
    auth = cfg.get("colab_auth") or DEF_COLAB_AUTH
    code = (
        "import json, sys\n"
        "from colab_cli.common import State\n"
        "from colab_cli.auth import AuthProvider\n"
        "st = State()\n"
        "st.auth_provider = AuthProvider(sys.argv[1])\n"
        "st.use_public_api = False\n"
        "s = st.store.get(sys.argv[2])\n"
        "if not s or not s.kernel_id:\n"
        "    raise SystemExit(2)\n"
        "for a in st.client.list_assignments():\n"
        "    if a.endpoint == s.endpoint:\n"
        "        info = a.runtime_proxy_info\n"
        "        s.token = info.token\n"
        "        s.url = info.url\n"
        "        s.token_expires_at = info.expires_at()\n"
        "        st.store.add(s)\n"
        "        print(json.dumps({'url': s.url, 'token': s.token, 'kernel_id': s.kernel_id}))\n"
        "        raise SystemExit(0)\n"
        "raise SystemExit(3)\n"
    )
    env = colab_subprocess_env(cfg)
    try:
        p = subprocess.run(
            [py, "-B", "-c", code, auth, session_name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            env=env,
            **_no_window_kwargs(),
        )
        if p.returncode != 0:
            return None
        lines = [l.strip() for l in (p.stdout or "").splitlines() if l.strip()]
        if not lines:
            return None
        d = json.loads(lines[-1])
        return d.get("url"), d.get("token"), d.get("kernel_id")
    except Exception:
        return None


def get_remote_kernel_status(cfg):
    """查询远端 Jupyter 内核真实 execution_state（绕开 colab status 仅读本地
    sessions.json s.running 标记的滞后问题）。返回 (state, detail) 或 (None, '')。"""
    sess_file = colab_sessions_json_path(cfg)
    if not sess_file.exists():
        return None, ""
    try:
        sessions = json.loads(sess_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None, ""
    s = sessions.get(cfg["session"])
    if not isinstance(s, dict):
        return None, ""
    url = (s.get("url") or "").strip()
    token = (s.get("token") or "").strip()
    kernel_id = (s.get("kernel_id") or "").strip()
    if not (url and token and kernel_id):
        return None, ""

    # 判断本地 token 是否过期（提前 60s 刷新）
    need_refresh = False
    exp_raw = str(s.get("token_expires_at") or "").strip()
    if exp_raw:
        try:
            exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
            if exp_dt.timestamp() - time.time() < 60:
                need_refresh = True
        except ValueError:
            pass

    if need_refresh:
        refreshed = _refresh_runtime_proxy_info(cfg, cfg["session"])
        if refreshed and all(refreshed):
            url, token, kernel_id = refreshed

    code, data = _http_get_kernel_json(url, kernel_id, token, cfg)
    if code in (401, 403):
        refreshed = _refresh_runtime_proxy_info(cfg, cfg["session"])
        if refreshed and all(refreshed):
            url, token, kernel_id = refreshed
            code, data = _http_get_kernel_json(url, kernel_id, token, cfg)

    if code != 200 or not isinstance(data, dict):
        return None, ""
    exec_state = str(data.get("execution_state") or "").strip().lower()
    la = str(data.get("last_activity") or "?")
    conns = data.get("connections", "?")
    if exec_state == "busy":
        return "BUSY", "远端内核真实 BUSY (last_activity=%s, conns=%s)" % (la, conns)
    if exec_state == "idle":
        return "IDLE", "远端内核确认 IDLE (last_activity=%s, conns=%s)" % (la, conns)
    if exec_state:
        return exec_state.upper(), "远端内核=%s (last_activity=%s, conns=%s)" % (exec_state, la, conns)
    return None, ""


def interrupt_remote_kernel(cfg):
    """仅用于手动部署时打断远端占用内核的前台 cell（不影响 setsid 隔离的 llama-server/隧道）。"""
    sess_file = colab_sessions_json_path(cfg)
    if not sess_file.exists():
        return False
    try:
        sessions = json.loads(sess_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    s = sessions.get(cfg["session"])
    if not isinstance(s, dict):
        return False
    url = (s.get("url") or "").strip()
    token = (s.get("token") or "").strip()
    kernel_id = (s.get("kernel_id") or "").strip()
    if not (url and token and kernel_id):
        return False
    refreshed = _refresh_runtime_proxy_info(cfg, cfg["session"])
    if refreshed and all(refreshed):
        url, token, kernel_id = refreshed
    api_url = (
        "%s/api/kernels/%s/interrupt?colab-runtime-proxy-token=%s"
        % (url.rstrip("/"), kernel_id, urllib.request.quote(token, safe=""))
    )
    req = urllib.request.Request(
        api_url,
        data=b"",
        headers={
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
        },
        method="POST",
    )
    proxy_env = cfg.get("proxy_env") or {}
    if proxy_env.get("HTTPS_PROXY") or proxy_env.get("HTTP_PROXY"):
        p_url = proxy_env.get("HTTPS_PROXY") or proxy_env.get("HTTP_PROXY")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": p_url, "https": p_url})
        )
    else:
        opener = urllib.request.build_opener()
    try:
        with opener.open(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _extract_remote_conns(detail):
    """从远端内核状态描述中解析 conns=<int>；解析不到返回 None。"""
    m = re.search(r"conns=(\d+)", str(detail or ""))
    return int(m.group(1)) if m else None


def _extract_last_activity_age_s(detail):
    """从远端内核状态描述中解析 last_activity=<ISO-UTC> 距今秒数；解析不到返回 None。"""
    m = re.search(r"last_activity=([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(?:Z|[+-][0-9:]+))", str(detail or ""))
    if not m:
        return None
    raw = m.group(1).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            return None
        age = time.time() - dt.timestamp()
        return max(0.0, age)
    except ValueError:
        return None


def get_status(cfg, force_remote=False):
    """返回 (state, detail)。state: BUSY / IDLE / UNKNOWN / ERR

    v2.6/v2.9: colab status 仅读本地 sessions.json 的 s.running 标记：
      - 本地报 IDLE/UNKNOWN 时可能因 WS 断连滞后，需查远端真实内核；
      - 当本地保活流已死 (force_remote=True) 时，本地 s.running 也可能残留脏 BUSY，
        必须向远端 /api/kernels/<id> 核验真实 execution_state 与活跃连接数 conns。
    """
    rc, out = run_colab(["status", "-s", cfg["session"]], cfg)
    if rc != 0:
        return "ERR", "rc=%s %s" % (rc, out[:180])
    m = re.search(r"Status:\s*([A-Za-z_]+)", out)
    st = m.group(1).upper() if m else "UNKNOWN"
    le = re.search(r"Last Execution:\s*(.+)", out)
    local_detail = le.group(1).strip() if le else "?"
    if st == "BUSY" and not force_remote:
        return st, local_detail
    # 本地报 IDLE/UNKNOWN 或 force_remote 时，查远端真实内核状态与 conns
    rst, rdetail = get_remote_kernel_status(cfg)
    if rst in ("BUSY", "IDLE"):
        if st != "BUSY" and rst == "BUSY":
            rdetail = rdetail + " [本地标记已清除]"
        return rst, rdetail
    return st, local_detail


def base_args(cfg):
    """colab CLI 公共参数；--auth 方式由 colab_auth 配置（换账号用）。"""
    return ["--no-public-api", "--auth", cfg.get("colab_auth") or DEF_COLAB_AUTH]


SESSION_RE = re.compile(r"\[([^\]]+)\]\s+(\S+)\s*\|\s*Hardware:\s*([A-Za-z0-9_]+)")


def gpu_targets(cfg):
    """目标 GPU 集合（缺省 G4/H100），并并入 gpu_types_cache.json 里
    解析出的服务端型号（v2.3：服务端改名后配置名与 Hardware 字段可能不同词）。"""
    p = cfg.get("provision") or {}
    tg = {g.strip().upper() for g in str(p.get("gpus") or "").split(",") if g.strip()}
    if not tg:
        tg = {"G4", "H100"}
    try:
        cache = json.loads(GPU_CACHE.read_text(encoding="utf-8-sig"))
        for v in (cache.get("resolved") or {}).values():
            if v:
                tg.add(str(v).strip().upper())
    except (OSError, ValueError):
        pass
    return tg


_COLAB_LOCK_PERM_RE = re.compile(
    r"(?:settings\.json\.lock|sessions\.json\.lock|filelock[\s\S]{0,160}permissionerror)",
    re.IGNORECASE,
)

_DIRECT_TOKEN_CACHE = {}
_RELAXED_LOCK_DIRS = set()


def _is_colab_lock_permission_error(text):
    raw = str(text or "")
    low = raw.lower()
    if not any(k in low for k in ("permissionerror", "winerror 5", "access is denied", "拒绝访问")):
        return False
    return bool(_COLAB_LOCK_PERM_RE.search(raw))


def relax_colab_lock_acls(cfg=None):
    """Best-effort on Windows: relax `0o600` owner-only ACLs created by filelock 4.x under
    elevated (Administrator) runs so a later non-elevated console window can still read/lock
    `settings.json.lock` and `sessions.json.lock` without hitting WinError 5."""
    if os.name != "nt":
        return False
    try:
        cfg_dir = colab_sessions_json_path(cfg).parent
        if not cfg_dir.is_dir():
            return False
        locks = [p for p in (cfg_dir / "settings.json.lock", cfg_dir / "sessions.json.lock") if p.exists()]
        if not locks:
            return False
        key = str(cfg_dir).lower()
        if key in _RELAXED_LOCK_DIRS:
            return False
        ok_any = False
        for lp in locks:
            p = subprocess.run(
                ["icacls", str(lp), "/grant", "*S-1-5-32-545:(M)"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=6,
                **_no_window_kwargs(),
            )
            if p.returncode == 0:
                ok_any = True
        if ok_any:
            _RELAXED_LOCK_DIRS.add(key)
        return ok_any
    except Exception:
        return False


def _build_direct_opener(cfg):
    proxy_env = (cfg or {}).get("proxy_env") or {}
    p_url = str(proxy_env.get("HTTPS_PROXY") or proxy_env.get("HTTP_PROXY") or "").strip()
    if p_url:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": p_url, "https": p_url}))
    return urllib.request.build_opener()


def _direct_get_access_token(cfg, *, force_refresh=False, timeout=15):
    """Obtain/cache an OAuth2 access_token directly from `colab_credentials_file` via stdlib HTTP
    (never touches `filelock` / `settings.json.lock`). Returns (token, err_str)."""
    cred_path = str((cfg or {}).get("colab_credentials_file") or "").strip()
    if not cred_path or not Path(cred_path).is_file():
        return None, "missing credentials file"
    now = time.time()
    cache_key = str(Path(cred_path).resolve())
    if not force_refresh:
        cached = _DIRECT_TOKEN_CACHE.get(cache_key)
        if cached and cached[1] > (now + 90.0):
            return cached[0], ""
    try:
        raw_c = json.loads(Path(cred_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return None, f"credentials read error: {exc}"
    rt = str(raw_c.get("refresh_token") or "").strip()
    cid = str(raw_c.get("client_id") or "").strip()
    csec = str(raw_c.get("client_secret") or "").strip()
    if not (rt and cid and csec):
        return None, "incomplete authorized_user credentials"
    from urllib.parse import urlencode

    form = urlencode(
        {
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": rt,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    opener = _build_direct_opener(cfg)
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        tok = str(data.get("access_token") or "").strip()
        exp_in = float(data.get("expires_in") or 3500)
        if not tok:
            return None, "oauth2 response missing access_token"
        _DIRECT_TOKEN_CACHE[cache_key] = (tok, time.time() + max(120.0, exp_in - 180.0))
        return tok, ""
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:240]
        return None, f"HTTP {exc.code}: {body}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _direct_colab_json(cfg, method, path, *, xsrf_token="", data=None, timeout=20):
    """Issue a direct REST call to `https://colab.research.google.com<path>` with Bearer auth.
    Returns (http_status, parsed_json_or_text)."""
    tok, err = _direct_get_access_token(cfg, timeout=min(15, timeout))
    if not tok:
        return 0, err
    url = "https://colab.research.google.com" + path
    sep = "&" if "?" in url else "?"
    url = f"{url}{sep}authuser=0"
    opener = _build_direct_opener(cfg)
    for attempt in range(2):
        headers = {
            "Accept": "application/json",
            "X-Colab-Client-Agent": "colab-cli",
            "Authorization": f"Bearer {tok}",
        }
        if xsrf_token:
            headers["X-Goog-Colab-Token"] = xsrf_token
        body_bytes = data
        if method.upper() == "POST" and body_bytes is None:
            body_bytes = b"{}"
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
        try:
            with opener.open(req, timeout=timeout) as resp:
                txt = resp.read().decode("utf-8", errors="replace")
                if txt.startswith(")]}'"):
                    txt = txt.split("\n", 1)[1] if "\n" in txt else txt[4:]
                txt_s = txt.strip()
                if not txt_s:
                    return resp.status, {}
                try:
                    return resp.status, json.loads(txt_s)
                except ValueError:
                    return resp.status, txt_s
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                tok2, err2 = _direct_get_access_token(cfg, force_refresh=True, timeout=min(15, timeout))
                if tok2:
                    tok = tok2
                    continue
                return 401, err2 or "HTTP 401"
            return exc.code, exc.read().decode("utf-8", errors="ignore")[:300]
        except Exception as exc:
            return 0, f"{type(exc).__name__}: {exc}"
    return 0, "failed"


def list_sessions_via_direct_api(cfg, timeout=20):
    """Read-only fallback for `list_sessions` when `colab.exe` hits a Windows `.lock` WinError 5
    permission conflict. Queries `/tun/m/assignments` directly and reads `sessions.json` read-only."""
    status, data = _direct_colab_json(cfg, "GET", "/tun/m/assignments", timeout=timeout)
    if status != 200 or not isinstance(data, dict):
        return None
    name_by_ep = {}
    sess_file = colab_sessions_json_path(cfg)
    try:
        if sess_file.is_file():
            local_raw = json.loads(sess_file.read_text(encoding="utf-8-sig"))
            if isinstance(local_raw, dict):
                for s_name, s_val in local_raw.items():
                    if isinstance(s_val, dict) and s_val.get("endpoint"):
                        name_by_ep[str(s_val["endpoint"]).strip()] = str(s_name).strip()
    except (OSError, ValueError):
        pass
    res = []
    for a in data.get("assignments") or []:
        if not isinstance(a, dict):
            continue
        ep = str(a.get("endpoint") or "").strip()
        if not ep:
            continue
        acc = str(a.get("accelerator") or "NONE").strip().upper()
        hw = "CPU" if acc in ("", "NONE") else acc
        s_name = name_by_ep.get(ep, "?")
        res.append((s_name, hw, ep))
    return res


def unassign_endpoint_via_direct_api(cfg, endpoint, timeout=25):
    """Directly terminate a Colab assignment by `endpoint` via `/tun/m/unassign/<endpoint>`,
    bypassing `colab.exe` / `filelock` (works for orphan `[?]` sessions AND `.lock` WinError 5)."""
    ep = str(endpoint or "").strip()
    if not ep:
        return False, "empty endpoint"
    st_get, data_get = _direct_colab_json(cfg, "GET", f"/tun/m/unassign/{ep}", timeout=timeout)
    if st_get != 200 or not isinstance(data_get, dict) or not data_get.get("token"):
        return False, f"GET unassign HTTP {st_get}: {str(data_get)[:180]}"
    st_post, data_post = _direct_colab_json(
        cfg, "POST", f"/tun/m/unassign/{ep}", xsrf_token=str(data_get["token"]), data=b"{}", timeout=timeout
    )
    if 200 <= st_post < 300:
        return True, f"已通过直连接口释放实例 {ep}"
    return False, f"POST unassign HTTP {st_post}: {str(data_post)[:180]}"


def adopt_orphan_session(cfg, endpoint, preferred_name):
    """Adopt an orphan server-side session (`[?]`) into local `sessions.json` so `colab upload/exec/status`
    can target it by name. Tries `colab_cli` in the sibling venv first, then falls back to direct REST."""
    ep = str(endpoint or "").strip()
    desired = str(preferred_name or "").strip()
    if not ep or not desired or desired == "?":
        return None
    py = _sibling_venv_python(cfg)
    auth = (cfg or {}).get("colab_auth") or DEF_COLAB_AUTH
    if py:
        code = (
            "import json, sys\n"
            "from colab_cli.common import State\n"
            "from colab_cli.auth import AuthProvider\n"
            "from colab_cli.state import SessionState\n"
            "st = State()\n"
            "st.auth_provider = AuthProvider(sys.argv[1])\n"
            "st.use_public_api = False\n"
            "for a in st.client.list_assignments():\n"
            "    if a.endpoint == sys.argv[2]:\n"
            "        info = a.runtime_proxy_info\n"
            "        s = SessionState(\n"
            "            name=sys.argv[3],\n"
            "            token=info.token,\n"
            "            url=info.url,\n"
            "            endpoint=a.endpoint,\n"
            "            token_expires_at=info.expires_at(),\n"
            "            variant=a.variant.name,\n"
            "            accelerator=a.accelerator.value,\n"
            "            machine_shape=a.machine_shape.name,\n"
            "        )\n"
            "        st.store.add(s)\n"
            "        print(json.dumps({'ok': True, 'name': sys.argv[3]}))\n"
            "        raise SystemExit(0)\n"
            "raise SystemExit(3)\n"
        )
        try:
            p = subprocess.run(
                [py, "-B", "-c", code, auth, ep, desired],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                env=colab_subprocess_env(cfg),
                **_no_window_kwargs(),
            )
            if p.returncode == 0:
                relax_colab_lock_acls(cfg)
                return desired
        except Exception:
            pass
    # Fallback: fetch assignment via direct REST and merge into sessions.json atomically
    st, data = _direct_colab_json(cfg, "GET", "/tun/m/assignments", timeout=20)
    if st != 200 or not isinstance(data, dict):
        return None
    for a in data.get("assignments") or []:
        if not isinstance(a, dict) or str(a.get("endpoint") or "").strip() != ep:
            continue
        rpi = a.get("runtimeProxyInfo") if isinstance(a.get("runtimeProxyInfo"), dict) else {}
        tok = str(rpi.get("token") or "").strip()
        url = str(rpi.get("url") or "").strip()
        if not (tok and url):
            return None
        exp_sec = int(rpi.get("tokenExpiresInSeconds") or 3600)
        from datetime import timezone, timedelta

        exp_iso = (datetime.now(timezone.utc) + timedelta(seconds=exp_sec)).isoformat()
        var_map = {0: "DEFAULT", 1: "GPU", 2: "TPU"}
        shape_map = {0: "STANDARD", 1: "HIGH_RAM"}
        sess_file = colab_sessions_json_path(cfg)
        try:
            cur = json.loads(sess_file.read_text(encoding="utf-8-sig")) if sess_file.is_file() else {}
            if not isinstance(cur, dict):
                cur = {}
        except (OSError, ValueError):
            cur = {}
        cur[desired] = {
            "name": desired,
            "token": tok,
            "url": url,
            "endpoint": ep,
            "token_expires_at": exp_iso,
            "variant": var_map.get(a.get("variant"), "GPU"),
            "accelerator": str(a.get("accelerator") or "NONE").upper(),
            "machine_shape": shape_map.get(a.get("machineShape"), "STANDARD"),
            "kernel_id": None,
            "session_id": None,
            "last_execution": None,
            "running": None,
        }
        try:
            sess_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = sess_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
            os.replace(tmp, sess_file)
            return desired
        except OSError:
            return None
    return None


def _format_colab_cli_error(rc, out, colab_exe=""):
    """将 run_colab 失败原因转成界面可直接展示的简明中文诊断文案。"""
    raw = str(out or "").strip()
    exe_disp = str(colab_exe or "").strip() or "未配置"
    if _is_colab_lock_permission_error(raw):
        return "Colab 锁文件权限冲突（曾以管理员身份运行导致普通权限无法读取 .lock，请以管理员身份运行控制台或修复 .lock 权限）"
    if rc == -2:
        low = raw.lower()
        if "filenotfounderror" in low or "winerror 2" in low or "no such file" in low:
            return f"找不到 colab CLI（请在设置中检查 Colab CLI 路径，当前: {exe_disp}）"
        if "permissionerror" in low or "winerror 5" in low or "winerror 225" in low or "access is denied" in low:
            return f"无法启动 colab CLI（路径填成了文件夹、无权限或被杀毒软件拦截，当前: {exe_disp}）"
        if "winerror 193" in low or "not a valid win32" in low or "exec format error" in low:
            return f"colab CLI 不是有效可执行文件（Windows 请指向具体的 colab.exe，当前: {exe_disp}）"
        return f"启动 colab CLI 失败（{raw[:140]}）" if raw else f"启动 colab CLI 失败（当前: {exe_disp}）"
    if rc == -1:
        return "查询会话超时（请检查系统代理或网络连通性）"
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    snippet = " | ".join(lines[-2:])[:160] if lines else ""
    if _NETWORK_ERR_HINT_RE.search(raw):
        return f"查询会话网络/代理异常（请检查代理）: {snippet}" if snippet else "查询会话网络/代理异常（请检查代理）"
    if _HARD_AUTH_ERR_RE.search(raw):
        return f"查询会话鉴权失败（HTTP 401，请重授权）: {snippet}" if snippet else "查询会话鉴权失败（HTTP 401，请重授权）"
    if snippet:
        return f"查询会话失败（检查代理或凭证）: {snippet}"
    return "查询会话失败（检查代理或凭证）"


def list_sessions(cfg):
    """colab sessions（只列活跃会话）-> [(name, hardware, endpoint), ...]；
    查询失败返回 None（fail-open，由调用方决定），并将可读失败原因写入 cfg['_last_list_sessions_error']。
    当 Windows 下 `filelock` 锁文件权限冲突导致 `colab sessions` 报 WinError 5 时，自动走只读直连 API 兜底。"""
    rc, out = run_colab(["sessions"], cfg, timeout=45)
    if rc != 0:
        if _is_colab_lock_permission_error(out):
            direct = list_sessions_via_direct_api(cfg)
            if direct is not None:
                if isinstance(cfg, dict):
                    cfg["_last_list_sessions_error"] = ""
                return direct
        if isinstance(cfg, dict):
            cfg["_last_list_sessions_error"] = _format_colab_cli_error(rc, out, cfg.get("colab_exe", ""))
        return None
    relax_colab_lock_acls(cfg)
    if isinstance(cfg, dict):
        cfg["_last_list_sessions_error"] = ""
    res = []
    for line in out.splitlines():
        m = SESSION_RE.match(line.strip())
        if m:
            res.append((m.group(1), m.group(3).upper(), m.group(2)))
    return res


def discover_session(cfg, prefer_gpus=True):
    """找活跃会话用于接续。prefer_gpus=True 只认 gpu_targets 里的 GPU；
    False 时任一活跃会话都算。返回 (name, hw, endpoint) 或 None。"""
    sess = list_sessions(cfg)
    if not sess:
        return None
    if prefer_gpus:
        tg = gpu_targets(cfg)
        for s in sess:
            if s[1] in tg:
                return s
        return None
    return sess[0]


def get_status_follow(cfg, force_remote=False):
    """get_status + 会话自动接续：配置的会话不在活跃列表时，跟随第一个
    目标 GPU 的活跃会话（只改本轮 cfg；下轮 load_config 重新解析，
    success.json 更新后自然接回）。"""
    st, detail = get_status(cfg, force_remote=force_remote)
    if st != "ERR":
        return st, detail
    alt = discover_session(cfg)
    if alt is None:
        # v2.3: 目标 GPU 无匹配时（如服务端改名且无缓存），任一活跃会话兜底
        alt = discover_session(cfg, prefer_gpus=False)
    if alt and alt[0] != cfg["session"]:
        say("接续: 会话 %s 不在活跃列表，自动跟随 %s (%s)"
            % (cfg["session"], alt[0], alt[1]))
        cfg["session"], cfg["session_src"] = alt[0], "colab sessions 自动接续"
        st, detail = get_status(cfg, force_remote=force_remote)
    return st, detail


def stream_pid():
    """我们挂的保活流 PID（存活校验）；无或已死返回 None 并清 pid 文件。"""
    if not STREAM_PID.exists():
        return None
    try:
        pid = int(STREAM_PID.read_text().strip())
    except ValueError:
        STREAM_PID.unlink(missing_ok=True)
        return None
    if pid_running(pid):
        return pid
    STREAM_PID.unlink(missing_ok=True)
    return None


IS_NT = os.name == "nt"


def _detached_popen_kwargs():
    """返回跨平台彻底脱离父终端/父作业对象且绝对不弹出 CMD 黑窗的 Popen 参数。"""
    if IS_NT:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        return {
            "creationflags": flags,
            "startupinfo": si,
            "close_fds": True,
        }
    return {
        "start_new_session": True,
        "close_fds": True,
    }


def popen_extra():
    """兼容 colab_provision.py (Linux/Windows) 的 Popen 平台参数。"""
    if IS_NT:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def attach_stream(cfg):
    """挂持久保活流：colab exec --timeout 0 灌带 30s 心跳的 tail -F cell。
    cell 永不结束 -> CLI 常驻、内核持续 BUSY + WS 定期有帧 + conns>=1（防空闲回收的关键）。
    v2.9: 强制 PYTHONUTF8=1 防 Windows GBK 编码崩溃，stderr 落盘 colab_stream.log 便于排障。"""
    cmd = ([cfg["colab_exe"]] + base_args(cfg)
           + ["exec", "-s", cfg["session"], "--timeout", "0"])
    env = colab_subprocess_env(cfg)
    env["PYTHONUNBUFFERED"] = "1"
    err_fh = None
    try:
        err_fh = open(STREAM_LOG, "wb")
    except OSError:
        err_fh = None
    try:
        p = subprocess.Popen(
            cmd, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=(err_fh if err_fh is not None else subprocess.DEVNULL),
            text=True, encoding="utf-8", errors="replace", cwd=str(HERE),
            env=env, **_detached_popen_kwargs())
    except OSError as e:
        if err_fh is not None:
            try:
                err_fh.close()
            except OSError:
                pass
        return None, "启动失败 %s: %s" % (type(e).__name__, e)
    if err_fh is not None:
        try:
            err_fh.close()
        except OSError:
            pass
    try:
        p.stdin.write(cfg["stream_cmd"])
        p.stdin.close()
    except OSError:
        pass
    STREAM_PID.write_text(str(p.pid), encoding="utf-8")
    return p.pid, "已挂上 (PID %d)" % p.pid


def kill_pid(pid, tree=False):
    """跨平台终止进程（Windows 可选 /T 树杀，Linux 进程组 SIGTERM/SIGKILL）。"""
    if not pid:
        return
    if os.name == "nt":
        args = ["taskkill", "/PID", str(pid), "/F"]
        if tree:
            args.insert(3, "/T")
        subprocess.run(args, capture_output=True, **_no_window_kwargs())
        return

    def _send(sig):
        getpgid = getattr(os, "getpgid", None)
        killpg = getattr(os, "killpg", None)
        try:
            if tree and getpgid is not None and killpg is not None and getpgid(pid) == pid:
                killpg(pid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            pass

    _send(signal.SIGTERM)
    for _ in range(15):
        time.sleep(0.2)
        if not pid_running(pid):
            return
    _send(signal.SIGKILL)


def kill_tree(pid):
    """兼容 colab_provision.py (Linux/Windows) 的树杀别名。"""
    kill_pid(pid, tree=True)


def kill_stream():
    """树杀我们挂的保活流（Antigravity 等外部流不动）。返回 PID 或 None。"""
    pid = stream_pid()
    if not pid:
        return None
    kill_pid(pid, tree=True)
    STREAM_PID.unlink(missing_ok=True)
    return pid


def kernel_keepalive(cfg, state=None):
    """第 1 层（v2.10 远端实核 + 防误杀自流 + 幽灵 conns 自愈 + IDLE 自愈）：
    - 每轮直接核验远端 /api/kernels/<id> 的真实 execution_state / conns / last_activity；
    - 正在部署模型 (phase=deploying) 时直接跳过，绝不与 deploy_qwen4.py 抢占 Jupyter 内核；
    - 本地保活流 sid 存活且远端 BUSY 且 conns != 0 -> 绝不因本地 sessions.json 标记清除而误杀；
    - 远端 BUSY 但 conns == 0 -> 孤儿 cell（无 WS 客户端），立即中断并重挂；
    - 本地流不在 (sid is None) 且远端 BUSY + last_activity 停滞超 15 分钟连续 2 轮
      -> 判定为半开幽灵连接 (ghost conns=1)，中断旧 cell 并重挂新保活流。"""
    if state is None:
        state = {"idle_streak": 0, "ghost_busy_streak": 0}
    if _is_deploying_active(HERE, cfg):
        say("跳过本轮内核保活：当前实例正在部署模型 (phase=deploying)，避免抢占 Jupyter 内核")
        return
    sid = stream_pid()
    st, detail = get_status_follow(cfg, force_remote=True)
    if st == "ERR":
        say("ERR 内核状态查询失败: %s" % detail)
        return
    if st == "BUSY":
        conns = _extract_remote_conns(detail)
        act_age = _extract_last_activity_age_s(detail)
        if conns == 0:
            # 远端 conns=0 说明没有任何活跃 WS 客户端连着（无论本地 sid 是否僵死）！
            state["ghost_busy_streak"] = 0
            if sid:
                kill_stream()
                say("注意: 本地保活流 PID %d 仍在但远端 conns=0 (%s)，已清理死流并中断孤儿 cell 重挂..." % (sid, detail))
                sid = None
            else:
                say("注意: 本地保活流已断且远端 conns=0 (%s)，中断孤儿 cell 并立即重挂保活流..." % detail)
            if interrupt_remote_kernel(cfg):
                time.sleep(2)
            else:
                say("WARN 中断孤儿 cell 失败，尝试直接挂接保活流...")
            # 落入下方挂流逻辑
        elif sid is not None:
            # 关键修复 (v2.10)：本地流 sid 仍在运行且远端真实 BUSY (conns>=1)，
            # 绝对不能因为本地 sessions.json 缓存清除 ("[本地标记已清除]") 而误杀自己的保活流！
            state["idle_streak"] = 0
            state["ghost_busy_streak"] = 0
            say("OK  保活流运行中 (PID %d)，内核 BUSY (%s)" % (sid, detail))
            return
        elif act_age is not None and act_age >= 900.0:
            # 本地流不在 (sid is None)，远端虽报 BUSY + conns>=1，但 last_activity 已停滞 >=15 分钟
            state["ghost_busy_streak"] = int(state.get("ghost_busy_streak", 0)) + 1
            if state["ghost_busy_streak"] >= 2:
                say("注意: 本地流不在且远端 BUSY 但 last_activity 已停滞 %ds (conns=%s, 连续 %d 轮)，疑为幽灵连接，中断旧 cell 并重挂保活流..."
                    % (int(act_age), conns, state["ghost_busy_streak"]))
                state["ghost_busy_streak"] = 0
                if interrupt_remote_kernel(cfg):
                    time.sleep(2)
                else:
                    say("WARN 中断疑似幽灵 cell 失败，尝试直接挂接保活流...")
                # 落入下方挂流逻辑
            else:
                state["idle_streak"] = 0
                say("WARN 本地流不在，远端 BUSY 但 last_activity 已停滞 %ds (conns=%s) [观测 1/2]，下轮仍停滞将自动接管"
                    % (int(act_age), conns))
                return
        else:
            state["idle_streak"] = 0
            state["ghost_busy_streak"] = 0
            say("OK  内核 BUSY (%s)——活跃外部流维持中；本脚本的流未挂，断连或转 IDLE 时自动接管" % detail)
            return
    # IDLE / UNKNOWN / conns=0 孤儿 BUSY / 幽灵 BUSY -> 挂流
    state["ghost_busy_streak"] = 0
    if sid:
        kill_stream()      # 流在跑但内核 IDLE：疑指向旧会话，杀掉重挂
        say("注意: 旧保活流 PID %d 在跑但内核 %s，已杀掉重挂" % (sid, st))
    pid, desc = attach_stream(cfg)
    if not pid:
        say("ERR 保活流挂接失败: %s（下轮重试）" % desc)
        return
    say("--  内核 %s (%s)，%s ..." % (st, detail, desc))
    time.sleep(STREAM_SETTLE)
    st2, detail2 = get_status(cfg, force_remote=True)
    if st2 == "BUSY":
        state["idle_streak"] = 0
        say("OK  保活流生效，内核 BUSY (%s)" % detail2)
    else:
        state["idle_streak"] = int(state.get("idle_streak", 0)) + 1
        threshold = int(cfg.get("idle_restart_rounds", DEF_IDLE_RESTART_ROUNDS) or 0)
        say("WARN 流挂上 %ds 后内核仍 %s (%s) [连续 %d 轮]，下轮重试"
            % (STREAM_SETTLE, st2, detail2, state["idle_streak"]))
        if threshold > 0 and state["idle_streak"] >= threshold:
            say("自愈: 连续 %d 轮挂流未转 BUSY，执行 colab restart-kernel -s %s 清理卡死通道..."
                % (state["idle_streak"], cfg["session"]))
            kill_stream()
            rc_r, out_r = run_colab(["restart-kernel", "-s", cfg["session"]], cfg, timeout=45)
            state["idle_streak"] = 0
            if rc_r == 0:
                say("自愈: restart-kernel 成功，重新挂接保活流...")
                time.sleep(2)
                pid2, desc2 = attach_stream(cfg)
                if pid2:
                    time.sleep(STREAM_SETTLE)
                    st3, detail3 = get_status(cfg, force_remote=True)
                    say("自愈结果: %s -> %s (%s)" % (desc2, st3, detail3))
            else:
                say("WARN restart-kernel 返回 rc=%s: %s" % (rc_r, out_r[:180]))


def send_hello(cfg):
    if not cfg.get("base_url"):
        say("--  未配置或尚未生成模型 API 入口（单机模式待部署），本轮跳过 hello 探测")
        return
    url = cfg["base_url"] + "/chat/completions"
    payload = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 8,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    # 网关直连优先；若为单机 trycloudflare.com 则尊重系统代理
    if "trycloudflare.com" in url:
        opener = urllib.request.build_opener()
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        usage = data.get("usage", {})
        say("OK  模型回复已收到 (id=%s, tokens=%s)"
            % (data.get("id", "?"), usage.get("total_tokens", "?")))
    except urllib.error.HTTPError as e:
        say("ERR HTTP %s: %s" % (e.code, e.read().decode("utf-8", "ignore")[:200]))
    except Exception as e:
        say("ERR %s: %s" % (type(e).__name__, e))


def one_round(cfg, state=None):
    say("--  代理: %s" % cfg.get("proxy_desc", "?"))
    kernel_keepalive(cfg, state=state)
    send_hello(cfg)


def _sleep_checking_stop(seconds):
    """分段休眠，检测到手动 STOP_FILE 时提前返回 True。"""
    end_at = time.monotonic() + max(0, seconds)
    while True:
        if STOP_FILE.exists():
            return True
        rem = end_at - time.monotonic()
        if rem <= 0:
            return False
        time.sleep(min(5.0, rem))


def loop():
    other = get_pid()
    is_primary = True
    if other and other != os.getpid():
        is_primary = False
        say("注意: 已有保活进程 PID %d 在运行，本前台循环为并行调试实例"
            "（hello 各发各的；心跳有 BUSY 保护，不会重复刷内核）" % other)
    else:
        try:
            PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
    cfg = load_config()
    say("=== Colab 保活脚本启动 (PID=%d, session=%s 来自%s, 间隔 %d-%ds, 入口=%s, 代理=%s) ==="
        % (os.getpid(), cfg["session"], cfg["session_src"], cfg["min_interval"],
           cfg["max_interval"], cfg["base_url"], cfg.get("proxy_desc", "?")))
    state = {"idle_streak": 0}
    try:
        while True:
            if STOP_FILE.exists():
                say("检测到手动停止标记 (%s)，保活循环退出。" % STOP_FILE.name)
                break
            cfg = load_config()   # 每轮重解析，实例重建后自动跟随
            try:
                one_round(cfg, state=state)
            except Exception as e:   # 单轮异常不中断循环
                say("ERR 轮次异常 %s: %s" % (type(e).__name__, e))
            if STOP_FILE.exists():
                say("检测到手动停止标记 (%s)，保活循环退出。" % STOP_FILE.name)
                break
            wait = random.randint(cfg["min_interval"], cfg["max_interval"])
            nxt = datetime.fromtimestamp(time.time() + wait).strftime("%H:%M:%S")
            say("下次心跳 %ds 后 (~%s)" % (wait, nxt))
            if _sleep_checking_stop(wait):
                say("检测到手动停止标记 (%s)，保活循环退出。" % STOP_FILE.name)
                break
    finally:
        if is_primary:
            try:
                if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    PID_FILE.unlink(missing_ok=True)
            except OSError:
                pass


def _win_pid_running(pid, expected_names=None):
    """零子进程 Win32 API 校验 PID 存活（不拉起 tasklist.exe，绝不闪黑窗）。"""
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            if code.value != STILL_ACTIVE:
                return False
            if expected_names:
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(len(buf))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe_name = Path(buf.value).name.lower()
                    return any(name.lower() in exe_name for name in expected_names)
            return True
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def pid_running(pid, expected_names=None):
    """跨平台校验 PID 是否存活；Windows 下优先零子进程 Win32 API，避免任何黑窗闪烁。"""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        res = _win_pid_running(pid, expected_names=expected_names)
        if res is not None:
            return res
        out = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="gbk", errors="ignore",
            **_no_window_kwargs(),
        )
        text = (out.stdout or "").strip()
        if ('"%d"' % pid) not in text:
            return False
        if expected_names:
            first_col = text.splitlines()[0].split(",")[0].strip('"').lower()
            return any(name.lower() in first_col for name in expected_names)
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def get_pid():
    if not PID_FILE.exists():
        return None
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        PID_FILE.unlink(missing_ok=True)
        return None
    expected = ("python", "qwen4console") if os.name == "nt" else None
    if pid_running(pid, expected_names=expected):
        return pid
    PID_FILE.unlink(missing_ok=True)
    return None


def _python_launcher():
    if getattr(sys, "frozen", False):
        return sys.executable
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if os.name == "nt" and pyw.exists():
        return str(pyw)
    return sys.executable


def _self_cmd(args):
    if getattr(sys, "frozen", False):
        return [sys.executable, "--worker", "keepalive"] + list(args)
    return [_python_launcher(), str(SELF)] + list(args)


def _spawn_loop_process():
    cmd = _self_cmd(["loop"])
    stderr_target = subprocess.DEVNULL
    lf = None
    if os.name != "nt":
        try:
            lf = open(LOG_FILE, "ab")
            stderr_target = lf
        except OSError:
            lf = None
    try:
        p = subprocess.Popen(
            cmd,
            cwd=str(HERE),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_target,
            **_detached_popen_kwargs(),
        )
    finally:
        if lf is not None:
            try:
                lf.close()
            except OSError:
                pass
    PID_FILE.write_text(str(p.pid), encoding="utf-8")
    return p.pid


MACOS_LAUNCHD_LABEL = "com.qwen4console.watchdog"
MACOS_LAUNCHD_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LAUNCHD_LABEL}.plist"
LINUX_CRON_MARKER = "# Qwen4ColabKeepaliveWatchdog"


def _watchdog_status():
    """查询跨平台自动拉起守护任务状态（Windows 计划任务 / macOS launchd / Linux cron），返回 (installed, summary)。"""
    if os.name == "nt":
        p = subprocess.run(
            ["schtasks", "/Query", "/TN", WATCHDOG_TASK, "/FO", "LIST"],
            capture_output=True, text=True, encoding="gbk", errors="ignore",
            **_no_window_kwargs(),
        )
        if p.returncode != 0:
            return False, "未注册"
        nxt = ""
        for line in (p.stdout or "").splitlines():
            if "Next Run Time" in line or "下次运行时间" in line:
                nxt = line.split(":", 1)[-1].strip()
                break
        suffix = ("，下次巡检 %s" % nxt) if nxt else ""
        return True, "已启用 (计划任务 %s，每 %d 分钟+登录自动拉起%s)" % (WATCHDOG_TASK, WATCHDOG_INTERVAL_MIN, suffix)

    if sys.platform == "darwin":
        if MACOS_LAUNCHD_PLIST.exists():
            return True, "已启用 (macOS LaunchAgent %s，每 %d 分钟+登录自动拉起)" % (MACOS_LAUNCHD_LABEL, WATCHDOG_INTERVAL_MIN)
        return False, "未注册 (macOS LaunchAgent)"

    # Linux / POSIX user crontab
    if shutil.which("crontab"):
        p = subprocess.run(["crontab", "-l"], capture_output=True, text=True, errors="ignore")
        if p.returncode == 0 and LINUX_CRON_MARKER in (p.stdout or ""):
            return True, "已启用 (Linux user crontab，每 %d 分钟自动巡检拉起)" % WATCHDOG_INTERVAL_MIN
        return False, "未注册 (Linux user crontab)"
    return False, "未检测到 crontab（可配置 systemd --user timer 调用 ensure）"


def ensure_watchdog_task(quiet=False):
    """跨平台注册/刷新用户级守护任务（无需 root/管理员权限），每 2 分钟执行 `ensure`：
    - Windows: Task Scheduler XML
    - macOS: ~/Library/LaunchAgents/com.qwen4console.watchdog.plist
    - Linux: user crontab (*/2 * * * *)
    """
    if (os.environ.get("QWEN4_WORK_DIR") or "").strip():
        return True, "由全局多账号守护托管"

    if sys.platform == "darwin":
        try:
            import plistlib
            MACOS_LAUNCHD_PLIST.parent.mkdir(parents=True, exist_ok=True)
            prog_args = (
                [str(sys.executable), "--worker", "keepalive", "ensure"]
                if getattr(sys, "frozen", False)
                else [str(sys.executable), str(SELF), "ensure"]
            )
            plist_data = {
                "Label": MACOS_LAUNCHD_LABEL,
                "ProgramArguments": prog_args,
                "WorkingDirectory": str(HERE),
                "StartInterval": WATCHDOG_INTERVAL_MIN * 60,
                "RunAtLoad": True,
                "StandardOutPath": str(HERE / "watchdog.out.log"),
                "StandardErrorPath": str(HERE / "watchdog.err.log"),
            }
            with open(MACOS_LAUNCHD_PLIST, "wb") as fp:
                plistlib.dump(plist_data, fp)
            subprocess.run(["launchctl", "unload", str(MACOS_LAUNCHD_PLIST)], capture_output=True)
            r = subprocess.run(["launchctl", "load", "-w", str(MACOS_LAUNCHD_PLIST)], capture_output=True, text=True)
            if r.returncode == 0:
                return True, "已注册 macOS LaunchAgent %s (每 %d 分钟自动守护)" % (MACOS_LAUNCHD_LABEL, WATCHDOG_INTERVAL_MIN)
            return False, (r.stderr or r.stdout or "launchctl load failed").strip()[:160]
        except Exception as exc:
            return False, f"macOS LaunchAgent 注册失败: {exc}"

    if os.name != "nt":
        if not shutil.which("crontab"):
            return False, "系统未安装 crontab"
        try:
            import shlex
            if getattr(sys, "frozen", False):
                cmd_str = f"{shlex.quote(str(sys.executable))} --worker keepalive ensure"
            else:
                cmd_str = f"{shlex.quote(str(sys.executable))} {shlex.quote(str(SELF))} ensure"
            cron_line = f"*/{WATCHDOG_INTERVAL_MIN} * * * * {cmd_str} >/dev/null 2>&1 {LINUX_CRON_MARKER}"
            cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True, errors="ignore")
            lines = [ln for ln in (cur.stdout or "").splitlines() if LINUX_CRON_MARKER not in ln]
            lines.append(cron_line)
            new_tab = "\n".join(lines).rstrip() + "\n"
            r = subprocess.run(["crontab", "-"], input=new_tab, capture_output=True, text=True)
            if r.returncode == 0:
                return True, "已注册 Linux crontab 自动守护 (每 %d 分钟巡检)" % WATCHDOG_INTERVAL_MIN
            return False, (r.stderr or "crontab update failed").strip()[:160]
        except Exception as exc:
            return False, f"Linux crontab 注册失败: {exc}"
    if getattr(sys, "frozen", False):
        launcher = sys.executable
        args_str = "--worker keepalive ensure"
        tr_fallback = '"%s" --worker keepalive ensure' % launcher
    else:
        launcher = _python_launcher()
        args_str = '"%s" ensure' % str(SELF)
        tr_fallback = '"%s" "%s" ensure' % (launcher, str(SELF))
    user_id = os.environ.get("USERDOMAIN", "")
    user_name = os.environ.get("USERNAME", "")
    full_user = ("%s\\%s" % (user_id, user_name)) if (user_id and user_name) else user_name
    start_boundary = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    xml_body = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Auto-restart Qwen4 Colab keepalive unless manually stopped (colab_keepalive.STOP).</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <Delay>PT30S</Delay>
    </LogonTrigger>
    <TimeTrigger>
      <Repetition>
        <Interval>PT%(interval)dM</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>%(start)s</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>%(user)s</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>%(cmd)s</Command>
      <Arguments>%(args)s</Arguments>
      <WorkingDirectory>%(wd)s</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
""" % {
        "interval": WATCHDOG_INTERVAL_MIN,
        "start": _xml_escape(start_boundary),
        "user": _xml_escape(full_user),
        "cmd": _xml_escape(launcher),
        "args": _xml_escape(args_str),
        "wd": _xml_escape(str(HERE)),
    }

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-16") as tf:
            tf.write(xml_body)
            tmp_path = tf.name
        p = subprocess.run(
            ["schtasks", "/Create", "/F", "/TN", WATCHDOG_TASK, "/XML", tmp_path],
            capture_output=True, text=True, encoding="gbk", errors="ignore",
            **_no_window_kwargs(),
        )
        if p.returncode == 0:
            return True, "计划任务 %s 已就绪（每 %d 分钟+登录巡检）" % (WATCHDOG_TASK, WATCHDOG_INTERVAL_MIN)
        # 兜底：若 XML 含 LogonTrigger 在受限策略下被拒，退回纯分钟级 schtasks
        p2 = subprocess.run(
            [
                "schtasks", "/Create", "/F",
                "/SC", "MINUTE", "/MO", str(WATCHDOG_INTERVAL_MIN),
                "/TN", WATCHDOG_TASK,
                "/TR", tr_fallback,
            ],
            capture_output=True, text=True, encoding="gbk", errors="ignore",
            **_no_window_kwargs(),
        )
        if p2.returncode == 0:
            # 顺手解除默认的"电池供电不启动/切电池停止"限制，避免笔记本拔电后守护失效
            subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
                    "-DontStopIfGoingOnBatteries -StartWhenAvailable "
                    "-MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5); "
                    "Set-ScheduledTask -TaskName '%s' -Settings $s | Out-Null" % WATCHDOG_TASK,
                ],
                capture_output=True, text=True, encoding="gbk", errors="ignore",
                **_no_window_kwargs(),
            )
            return True, "计划任务 %s 已就绪（每 %d 分钟巡检，含电池模式）" % (WATCHDOG_TASK, WATCHDOG_INTERVAL_MIN)
        err = ((p.stderr or p.stdout or "") + " | " + (p2.stderr or p2.stdout or "")).strip()
        if not quiet:
            say("WARN 注册自动守护计划任务失败: %s" % err[:200])
        return False, err[:200]
    finally:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


def _is_deploying_active(ka_dir=None, cfg=None):
    """检查当前账号是否正处于部署阶段 (pipeline_status.json phase=='deploying' 且部署进程存活)。"""
    d = Path(ka_dir) if ka_dir is not None else HERE
    expected = ("python", "qwen4console") if os.name == "nt" else None
    candidates = []
    if isinstance(cfg, dict) and cfg.get("provisioner_state_dir"):
        candidates.append(Path(str(cfg["provisioner_state_dir"])) / "pipeline_status.json")
    candidates.append(d.parent / "provisioner_state" / "pipeline_status.json")
    candidates.append(PROVISIONER_DIR / "state" / "pipeline_status.json")
    seen = set()
    for p in candidates:
        key = str(p)
        if key in seen or not p.exists():
            continue
        seen.add(key)
        try:
            st = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(st, dict) or st.get("phase") != "deploying":
            continue
        for pid_key in ("deploy_pid", "pid"):
            raw_pid = st.get(pid_key)
            try:
                pid_i = int(raw_pid)
            except (TypeError, ValueError):
                pid_i = 0
            if pid_i > 0 and pid_running(pid_i, expected_names=expected):
                return True
        # Also honor a live colab_provision.pid wrapper in the same ka_dir
        wp = d / "colab_provision.pid"
        if wp.exists():
            try:
                wpid = int(wp.read_text(encoding="utf-8-sig").strip())
                if wpid > 0 and pid_running(wpid, expected_names=expected):
                    return True
            except (OSError, ValueError):
                pass
    return False


def _is_provisioning_active(ka_dir=None):
    """检查指定保活工作目录是否正处于抢占/部署流水线中，避免守护任务在抢占或部署期间拉起空转保活。"""
    d = Path(ka_dir) if ka_dir is not None else HERE
    pf = d / "colab_provision.pid"
    expected = ("python", "qwen4console") if os.name == "nt" else None
    if pf.exists():
        try:
            pid = int(pf.read_text(encoding="utf-8-sig").strip())
            if pid_running(pid, expected_names=expected):
                return True
        except (OSError, ValueError):
            pass
    return _is_deploying_active(d)


def cmd_ensure():
    """自动守护入口（供计划任务/cron 定期调用）：
    - 若已启用多账号池（accounts/*/profile.json 存在），仅巡检多账号池中所有已启用的保活进程，
      不再拉起旧版单账号根目录保活（避免双轨冲突）；
    - 否则按单账号模式守护根目录保活循环（存在 STOP 标记或正在抢占时绝不重启）。"""
    accts_dir = HERE.parent / "accounts"
    has_multi = (
        not (os.environ.get("QWEN4_WORK_DIR") or "").strip()
        and accts_dir.is_dir()
        and any((d / "profile.json").exists() for d in accts_dir.iterdir() if d.is_dir())
    )
    try:
        if not has_multi and not STOP_FILE.exists() and not _is_provisioning_active(HERE) and not get_pid():
            cfg = load_config()
            pid = _spawn_loop_process()
            say("自动守护: 检测到保活循环未运行且无手动停止标记，已自动拉起 PID %d (session=%s)"
                % (pid, cfg["session"]))
    finally:
        _ensure_multi_account_profiles()


def _ensure_multi_account_profiles():
    """Global watchdog hook: ensure every enabled, non-stopped multi-account profile keepalive is running."""
    if (os.environ.get("QWEN4_WORK_DIR") or "").strip():
        return
    accts_dir = HERE.parent / "accounts"
    if not accts_dir.is_dir():
        return
    for pdir in sorted(accts_dir.iterdir()):
        ka_dir = pdir / "keepalive"
        if not (ka_dir / "colab_config.json").exists():
            continue
        if (ka_dir / "colab_keepalive.STOP").exists():
            continue
        if not (ka_dir / "colab_keepalive.ENABLED").exists():
            continue
        if _is_provisioning_active(ka_dir):
            continue
        env = os.environ.copy()
        env["QWEN4_WORK_DIR"] = str(ka_dir)
        env["QWEN4_PROVISIONER_DIR"] = str(PROVISIONER_DIR)
        try:
            subprocess.run(
                _self_cmd(["ensure"]),
                cwd=str(ka_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                env=env,
                **_no_window_kwargs(),
            )
        except Exception:
            pass


def cmd_start():
    # 手动启动即清除手动停止标记，并注册/刷新自动守护任务
    was_stopped = STOP_FILE.exists()
    STOP_FILE.unlink(missing_ok=True)
    if (os.environ.get("QWEN4_WORK_DIR") or "").strip():
        try:
            (HERE / "colab_keepalive.ENABLED").write_text(
                datetime.now().isoformat(timespec="seconds") + "\n", encoding="utf-8"
            )
        except OSError:
            pass
    wd_ok, wd_msg = ensure_watchdog_task(quiet=True)

    pid = get_pid()
    if pid:
        print("已接续到运行中的保活进程 (PID %d)，不新开。"
              "查看状态/日志即指向该进程。" % pid)
        if was_stopped:
            print("已清除手动停止标记 (%s)。" % STOP_FILE.name)
        if wd_ok:
            print("自动守护: %s。" % wd_msg)
        return
    cfg = load_config()
    new_pid = _spawn_loop_process()
    print("已启动，PID %d。session=%s，立即跑第一轮保活，之后每 %d-%d 秒一轮。"
          % (new_pid, cfg["session"], cfg["min_interval"], cfg["max_interval"]))
    if wd_ok:
        print("自动守护: %s（意外退出/开机将自动重启，仅手动停止保活后不再重启）。" % wd_msg)
    elif os.name == "nt":
        print("提示: 自动守护计划任务注册失败 (%s)，保活主循环仍已启动。" % wd_msg)


def cmd_stop():
    # 先写手动停止标记，防止守护任务在杀进程瞬间拉起
    (HERE / "colab_keepalive.ENABLED").unlink(missing_ok=True)
    try:
        STOP_FILE.write_text(
            "manual_stop %s\n" % datetime.now().isoformat(timespec="seconds"),
            encoding="utf-8",
        )
    except OSError as e:
        print("WARN 写入手动停止标记失败: %s" % e)

    pid = get_pid()
    if pid:
        kill_pid(pid, tree=False)
        PID_FILE.unlink(missing_ok=True)
        say("=== 手动停止保活循环 (PID %d)，已写入 %s，自动守护暂停 ===" % (pid, STOP_FILE.name))
        print("已停止保活循环 (PID %d)。" % pid)
    else:
        print("保活循环未在运行。")
    sid = kill_stream()
    print("保活流: %s" % ("已停 (PID %d)。" % sid if sid
                          else "无（外部流不动）。"))
    print("自动守护: 已暂停（写入 %s，不会自动重启；下次运行「05启动保活.bat」即可恢复）。" % STOP_FILE.name)


def cmd_uninstall_watchdog():
    if sys.platform == "darwin":
        if MACOS_LAUNCHD_PLIST.exists():
            subprocess.run(["launchctl", "unload", "-w", str(MACOS_LAUNCHD_PLIST)], capture_output=True)
            MACOS_LAUNCHD_PLIST.unlink(missing_ok=True)
            print("已卸载 macOS LaunchAgent 守护任务 %s。" % MACOS_LAUNCHD_LABEL)
        else:
            print("未找到 macOS LaunchAgent 守护任务。")
        return
    if os.name != "nt":
        if shutil.which("crontab"):
            cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True, errors="ignore")
            if cur.returncode == 0 and LINUX_CRON_MARKER in (cur.stdout or ""):
                lines = [ln for ln in (cur.stdout or "").splitlines() if LINUX_CRON_MARKER not in ln]
                new_tab = ("\n".join(lines).rstrip() + "\n") if lines else ""
                subprocess.run(["crontab", "-"], input=new_tab, capture_output=True, text=True)
                print("已卸载 Linux crontab 自动守护任务。")
                return
        print("未找到自动守护任务。")
        return
    p = subprocess.run(
        ["schtasks", "/Delete", "/F", "/TN", WATCHDOG_TASK],
        capture_output=True, text=True, encoding="gbk", errors="ignore",
        **_no_window_kwargs(),
    )
    if p.returncode == 0:
        print("已卸载自动守护计划任务 %s。" % WATCHDOG_TASK)
    else:
        print("未找到或卸载失败: %s" % ((p.stderr or p.stdout or "").strip()))


def tail(n=8):
    if not LOG_FILE.exists():
        return "(暂无日志)"
    lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
    return "\n".join(lines[-n:]) if lines else "(日志为空)"


def parse_watch_interval(args, default_interval=5):
    """从命令行附加参数中解析 --watch [秒数] / -w [秒数]。未指定返回 None。"""
    args = list(args or [])
    for i, tok in enumerate(args):
        if tok in ("--watch", "-w"):
            if i + 1 < len(args):
                try:
                    return max(1, int(float(args[i + 1])))
                except ValueError:
                    pass
            return max(1, int(default_interval))
        if tok.startswith("--watch="):
            try:
                return max(1, int(float(tok.split("=", 1)[1])))
            except ValueError:
                return max(1, int(default_interval))
    return None


def run_watch_loop(title, render_fn, interval_s=5, max_ticks=0):
    """零闪烁实时刷新循环：先在内存中完整渲染下一帧，再清屏一次性输出。
    仅执行只读查询，关闭窗口或按 Ctrl+C 退出绝不影响任何后台进程。"""
    tick = 0
    try:
        while True:
            buf = io.StringIO()
            t0 = time.monotonic()
            with contextlib.redirect_stdout(buf):
                try:
                    render_fn(tick)
                except Exception as exc:
                    print("刷新异常: %s: %s" % (type(exc).__name__, exc))
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            header = (
                "========================================================================\n"
                " %s | 刷新时间: %s | 每 %ds 自动刷新\n"
                " 提示: 直接关闭本窗口或按 Ctrl+C 退出，绝不影响任何后台保活/抢占进程\n"
                "========================================================================\n\n"
                % (title, now_str, interval_s)
            )
            os.system("cls" if os.name == "nt" else "clear")
            sys.stdout.write(header + buf.getvalue())
            sys.stdout.flush()
            tick += 1
            if max_ticks > 0 and tick >= max_ticks:
                break
            elapsed = time.monotonic() - t0
            sleep_s = max(0.5, interval_s - elapsed)
            # 分段休眠使 Ctrl+C 立即响应
            end_at = time.monotonic() + sleep_s
            while time.monotonic() < end_at:
                time.sleep(min(0.3, max(0.0, end_at - time.monotonic())))
    except KeyboardInterrupt:
        print("\n已退出实时监控（后台进程继续正常运行）。")


def _render_status_once(cache=None, remote_ttl=30):
    pid = get_pid()
    manual_stop = STOP_FILE.exists()
    if pid:
        proc_desc = "运行中 (PID %d)" % pid
    elif manual_stop:
        proc_desc = "已手动停止（存在 %s，不会自动重启）" % STOP_FILE.name
    else:
        proc_desc = "未运行（无手动停止标记，守护巡检将自动拉起）"
    print("进程: %s" % proc_desc)
    _, wd_desc = _watchdog_status()
    print("自动守护: %s" % wd_desc)
    sid = stream_pid()
    print("保活流: %s" % ("运行中 (PID %d，带 30s 心跳持久流)" % sid if sid
                          else "无（循环巡检到 IDLE 或 conns=0 时自动挂上）"))
    print("")
    print("最近日志 (%s):" % LOG_FILE.name)
    print(tail(10))
    print("")
    print("实时 Colab 状态:")
    cfg = load_config()
    print("  代理: %s" % cfg.get("proxy_desc", "?"))
    now = time.monotonic()
    if cache is not None and cache.get("text") and (now - cache.get("ts", 0.0)) < remote_ttl:
        print(cache["text"] + "  (缓存，每 %ds 刷新一次远端)" % remote_ttl)
    else:
        st, detail = get_status_follow(cfg, force_remote=(sid is None))
        line = "  session=%s -> %s %s" % (cfg["session"], st, detail)
        print(line)
        if cache is not None:
            cache["text"] = line
            cache["ts"] = now


def cmd_status(extra_args=None):
    interval = parse_watch_interval(extra_args, default_interval=10)
    if interval is None:
        _render_status_once()
        return
    cache = {}
    run_watch_loop(
        "Qwen4 保活实时状态",
        lambda _tick: _render_status_once(cache=cache, remote_ttl=30),
        interval_s=interval,
    )


def cmd_now():
    pid = get_pid()
    if pid and pid != os.getpid():
        print("（主循环 PID %d 也在运行；本轮为额外一轮，BUSY 时心跳自动跳过）" % pid)
    cfg = load_config()
    say("=== 手动保活一次 (session=%s) ===" % cfg["session"])
    one_round(cfg)


def cmd_config(cfg=None):
    if cfg is None:
        cfg = load_config()
    print("生效配置（colab_config.json > provisioner state > 内置默认）:")
    print("  session       = %s   (来源: %s)"
          % (cfg["session"], cfg["session_src"]))
    print("  colab_exe     = %s" % cfg["colab_exe"])
    print("  colab_auth    = %s" % cfg.get("colab_auth", DEF_COLAB_AUTH))
    print("  保活流 cell   = %r" % cfg.get("stream_cmd", DEF_STREAM_CMD))
    print("  IDLE 自愈     = %s" % ("连续 %d 轮 IDLE 自动 restart-kernel" % cfg["idle_restart_rounds"]
                                    if cfg.get("idle_restart_rounds", 0) > 0 else "关闭"))
    print("  provisioner   = %s" % cfg["provisioner_dir"])
    print("  base_url      = %s" % cfg["base_url"])
    print("  api_key       = %s...%s"
          % (cfg["api_key"][:12], cfg["api_key"][-6:]))
    print("  model         = %s" % cfg["model"])
    print("  colab_proxy   = %s" % (cfg["proxy_mode"] or "(空=强制直连)"))
    print("  实际代理      = %s" % cfg["proxy_desc"])
    print("  vps_proxy_url = %s" % cfg["vps_proxy"])
    print("  心跳间隔      = %d-%d s" % (cfg["min_interval"], cfg["max_interval"]))
    print("  provision 段  = %s"
          % (cfg["provision"] or "(未配置，用抢占器内置默认)"))


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    extra = sys.argv[2:]
    handlers = {
        "start": cmd_start,
        "stop": cmd_stop,
        "ensure": cmd_ensure,
        "status": cmd_status,
        "now": cmd_now,
        "loop": loop,
        "config": cmd_config,
        "uninstall-watchdog": cmd_uninstall_watchdog,
    }
    fn = handlers.get(cmd)
    if fn is None:
        print("未知命令: %s\n可用: start / stop / ensure / status [--watch N] / now / loop / config / uninstall-watchdog"
              % cmd)
        sys.exit(2)
    if cmd == "status":
        fn(extra)
    else:
        fn()


if __name__ == "__main__":
    main()
