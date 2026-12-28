#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Colab 实例抢占包装脚本（colab_provisioner.py 的任务化入口）
============================================================

Antigravity 写的 colab_provisioner.py 负责「反复重试直到抢到 GPU 实例」：
  - 单实例锁（state/provisioner.lock + provisioner.pid，重复启动 rc=3 退出）
  - STOP 文件优雅退出（state/STOP，sleep 每 0.5s 检查一次）
  - 抢到后 finalize_success 写 state/success.json 并退出（exit 0）
  - 已有匹配会话在跑 -> 直接收养（already_active），不破坏现有实例
  - 启动时删旧 success.json（重抢占期间保活回退到配置/默认 session）

本包装脚本把日常操作变成命令。配置读同目录 colab_config.json
（与 colab_keepalive.py 共享）；代理解析复用 colab_keepalive 的
load_config / resolve_proxy_env，hello 之外的 colab 子进程自动带代理：

  python colab_provision.py start          # 后台启动抢占（幂等；启动前先拉
                                           #   服务端 GPU 型号列表解析配置名；
                                           #   已有 G4/H100 实例在跑 -> 直接跳过）
  python colab_provision.py stop           # 写 STOP 文件优雅停止（10s 不退则树杀）
  python colab_provision.py status         # 抢占进程 / 上次状态 / 日志 / 会话状态
  python colab_provision.py stop-instance  # colab stop -s <session> 停掉当前实例
  python colab_provision.py nightly        # 收工：停当前实例 + 启动抢占第二天的
  python colab_provision.py sync           # 共享配置 -> 抢占器 config.json
  python colab_provision.py config         # 打印生效配置

典型晚间流程（双击「收工抢占.bat」= nightly）：
  1) 停掉今天的实例，释放 GPU；
  2) 抢占器开始重试（按 provision.gpus 轮转，单轮 120-180s 超时）；
  3) 抢到后 state/success.json 更新，保活脚本每轮重读配置自动跟上新实例。

日志：colab_provision.log（本目录）；抢占器自身日志在
provisioner_dir\state\provisioner.log 与 provisioner.out.log。
"""
import difflib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import colab_keepalive as ka  # noqa: E402  复用 load_config/get_status/run_colab/pid_running

WORK_DIR = ka.HERE
PROVISIONER_SCRIPT = "colab_provisioner.py"
WRAPPER_LOG = WORK_DIR / "colab_provision.log"
WRAPPER_PID = WORK_DIR / "colab_provision.pid"
SELF_SCRIPT = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else (HERE / "colab_provision.py")

# v2.3: 服务端 GPU 型号解析（每次启动抢占前拉 colab new --help 的 Supported 列表）
SUPPORTED_RE = re.compile(r"GPU accelerator variant\.\s*Supported:\s*([^.]+)\.")
GPU_ALIASES = {           # 配置名 -> 服务端可能使用的别名/硬件全称关键词
    "G4": ["RTX PRO 6000", "RTX6000", "PRO 6000", "PRO6000", "BLACKWELL"],
    "H100": ["H100 NVL", "H100NVL", "H100 80G"],
    "A100": ["A100 80G", "A10080G", "A100X"],
}


def state_dir(cfg):
    raw_sd = str((cfg or {}).get("provisioner_state_dir") or "").strip()
    if raw_sd:
        return Path(raw_sd)
    return Path(cfg["provisioner_dir"]) / "state"


def wlog(msg):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(WRAPPER_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def provisioner_pid(cfg):
    """返回正在运行的抢占器 PID（provisioner.pid + 进程存活校验）。"""
    pf = state_dir(cfg) / "provisioner.pid"
    if not pf.exists():
        return None
    try:
        pid = int(pf.read_text(encoding="utf-8-sig").strip())
    except ValueError:
        return None
    return pid if ka.pid_running(pid) else None


def wrapper_pid():
    """返回正在运行的流水线/包装器 PID（colab_provision.pid + 存活校验）。"""
    if not WRAPPER_PID.exists():
        return None
    try:
        pid = int(WRAPPER_PID.read_text(encoding="utf-8-sig").strip())
    except ValueError:
        WRAPPER_PID.unlink(missing_ok=True)
        return None
    if ka.pid_running(pid):
        return pid
    WRAPPER_PID.unlink(missing_ok=True)
    return None


def _pipeline_status_path(cfg):
    return state_dir(cfg) / "pipeline_status.json"


def _write_pipeline_status(cfg, phase, **extra):
    p = _pipeline_status_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "phase": phase,
        "pid": os.getpid(),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    data.update(extra)
    try:
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        pass


def _read_pipeline_status(cfg):
    p = _pipeline_status_path(cfg)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _sg_fixed_url(cfg):
    try:
        raw = json.loads(ka.CONFIG_FILE.read_text(encoding="utf-8-sig"))
        if raw.get("sg_fixed_url"):
            return str(raw["sg_fixed_url"]).rstrip("/")
    except (OSError, ValueError):
        pass
    base = str(cfg.get("base_url") or "").rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _gateway_enabled(cfg):
    if "gateway_enabled" in cfg:
        return bool(cfg["gateway_enabled"])
    return bool(_sg_fixed_url(cfg))


def _prov_bool(cfg, key, default=True):
    p = cfg.get("provision") or {}
    val = p.get(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(val)


def fetch_gateway_status(cfg, timeout=10):
    """直连查询 dreammeet 网关 /_gateway/status，返回 (http_status, data_or_err)。"""
    url = _sg_fixed_url(cfg) + "/_gateway/status"
    headers = {"Accept": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + str(cfg["api_key"])
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="ignore")[:300]
    except Exception as e:
        return 0, "%s: %s" % (type(e).__name__, e)


def _print_gateway_summary(cfg, compact=False):
    if not _gateway_enabled(cfg):
        sd = state_dir(cfg)
        dp = sd / "deploy_result.json"
        if dp.exists():
            try:
                dep = json.loads(dp.read_text(encoding="utf-8-sig"))
                pub = dep.get("public_url") or dep.get("cloudflare_url") or "尚未生成"
                print("运行模式: 单机直连模式（免 VPS） | 公网入口: %s" % pub)
                return True
            except (OSError, ValueError):
                pass
        print("运行模式: 单机直连模式（免 VPS，未启用负载均衡网关）")
        return True
    gw_url = _sg_fixed_url(cfg)
    if not gw_url:
        print("网关状态: 尚未配置 sg_fixed_url（可在设置中填入网关域名，或关闭负载均衡切换为单机直连模式）")
        return False
    st, data = fetch_gateway_status(cfg, timeout=8)
    if st != 200 or not isinstance(data, dict):
        print("网关状态 (%s): 查询失败 (HTTP %s: %s)" % (gw_url, st, str(data)[:160]))
        return False
    nodes = data.get("nodes") or []
    models = data.get("models") or {}
    stats = data.get("routing_stats") or {}
    if compact:
        model_desc = ", ".join("%s(%d台)" % (m, len(ns)) for m, ns in models.items()) or "无"
        print("dreammeet 网关 (%s): %s | 活跃节点 %d/%d | 模型: %s"
              % (gw_url, data.get("status", "?"), data.get("healthy_nodes", 0),
                 data.get("total_discovered_nodes", 0), model_desc))
        return True

    print("dreammeet 负载均衡网关状态 (%s):" % gw_url)
    print("  状态       = %s (运行 %.0fs, 发现模式=%s)"
          % (data.get("status", "?"), float(data.get("uptime_s") or 0),
             data.get("discovery_mode", "?")))
    print("  活跃节点   = %d / %d"
          % (data.get("healthy_nodes", 0), data.get("total_discovered_nodes", 0)))
    print("  路由统计   = 总路由 %d | 故障切换 %d | 缓存亲和命中 %d / 未命中 %d (缓存项 %d)"
          % (stats.get("total_routed", 0), stats.get("total_failovers", 0),
             stats.get("affinity_hits", 0), stats.get("affinity_misses", 0),
             stats.get("affinity_entries", 0)))
    print("")
    print("已聚合模型:")
    if models:
        for m, ns in models.items():
            print("  - %s  ->  %s" % (m, ", ".join(ns)))
    else:
        print("  (暂无活跃模型)")
    print("")
    print("节点明细:")
    if not nodes:
        print("  (暂无已接入节点)")
    else:
        for n in nodes:
            flag = "UP  " if n.get("healthy") else "DOWN"
            slots = ("%d/%d" % (n.get("slots_busy", 0), n.get("slots_total", 0))
                     if n.get("slots_total") else "n/a")
            ms = ", ".join(n.get("models") or []) or "-"
            err = (" | err=%s" % n["last_error"]) if n.get("last_error") else ""
            print("  [%s] %-16s | %-12s | slots=%-5s | inflight=%d | %.0fms | %s%s"
                  % (flag, n.get("id", "?"), n.get("backend_kind", "?"), slots,
                     n.get("inflight", 0), float(n.get("latency_ms") or 0), ms, err))
    return True


def cmd_gateway(cfg, extra_args=None):
    interval = ka.parse_watch_interval(extra_args, default_interval=3)
    if interval is None:
        _print_gateway_summary(cfg, compact=False)
        return
    ka.run_watch_loop(
        "dreammeet 网关节点实时监控",
        lambda _tick: _print_gateway_summary(ka.load_config(), compact=False),
        interval_s=interval,
    )


def _format_gpu_spec(p):
    gpus_str = str(p.get("gpus") or "G4,H100")
    rounds = p.get("gpu_rounds")
    if not isinstance(rounds, dict) or not rounds:
        return gpus_str
    base = [g.strip().upper() for g in gpus_str.split(",") if g.strip()]
    for k in rounds:
        ku = str(k).strip().upper()
        if ku and ku not in base:
            base.append(ku)
    parts = []
    for g in base:
        raw_cnt = rounds.get(g, rounds.get(g.lower(), 1))
        try:
            cnt = int(raw_cnt)
        except (TypeError, ValueError):
            cnt = 1
        if cnt <= 0:
            continue
        parts.append("%s:%d" % (g, cnt) if cnt > 1 else g)
    return ",".join(parts) if parts else gpus_str


def build_args(cfg, prov=None):
    p = prov if isinstance(prov, dict) else (cfg.get("provision") or {})
    prov_dir = Path(cfg["provisioner_dir"])
    args = [str(prov_dir / PROVISIONER_SCRIPT),
            "--state-dir", str(state_dir(cfg))]
    gpu_spec = _format_gpu_spec(p)
    if gpu_spec:
        args += ["--gpus", gpu_spec]
    if p.get("session_prefix"):
        args += ["--session-prefix", str(p["session_prefix"])]
    if p.get("min_timeout"):
        args += ["--min-timeout", str(int(p["min_timeout"]))]
    if p.get("max_timeout"):
        args += ["--max-timeout", str(int(p["max_timeout"]))]
    if p.get("max_attempts"):
        args += ["--max-attempts", str(int(p["max_attempts"]))]
    if p.get("high_mem"):
        args += ["--high-mem"]
    eff_auth = str(cfg.get("colab_auth") or p.get("auth") or "").strip()
    if cfg.get("colab_credentials_file"):
        eff_auth = "adc"
    if eff_auth:
        args += ["--auth", eff_auth]
    if cfg.get("colab_exe"):
        args += ["--colab-exe", str(cfg["colab_exe"])]
    return args


def _norm_gpu(s):
    """型号名归一化：大写 + 去非字母数字（"A100 80G" -> "A10080G"）。"""
    return re.sub(r"[^A-Z0-9]+", "", str(s).upper())


def fetch_supported_gpus(cfg):
    """拉服务端支持的 GPU 型号列表：解析 colab new --help 输出里的
    "GPU accelerator variant. Supported: T4, L4, G4, H100, A100."。
    CLI 不可用/措辞变化时返回 None（调用方 fail-open）。"""
    rc, out = ka.run_colab(["new", "--help"], cfg, timeout=30)
    if rc != 0:
        return None
    cleaned = re.sub(r"\s+", " ", re.sub(r"[|+\-=\u2500-\u257f]+", " ", out))
    m = SUPPORTED_RE.search(cleaned)
    if m:
        items = [g.strip() for g in m.group(1).split(",") if g.strip()]
        if items:
            return items
    for mm in re.finditer(r"Supported:\s*([^.]+)\.", cleaned):   # 措辞变化兜底
        items = [g.strip() for g in mm.group(1).split(",") if g.strip()]
        if items and not ({"V5E1", "V6E1"} & {g.upper() for g in items}):
            return items
    return None


def resolve_gpu_name(name, supported):
    """配置型号名 -> 服务端支持列表里的对应型号。
    返回 (型号, 方式)，方式 ∈ exact / alias(包含或别名表) / fuzzy(近似) / none。"""
    u = _norm_gpu(name)
    if not u or not supported:
        return name, "none"
    ups = [_norm_gpu(s) for s in supported]
    for s, su in zip(supported, ups):                          # 1) 精确
        if su == u:
            return s, "exact"
    for s, su in zip(supported, ups):                          # 2) 包含（G4->G4X 等）
        if u in su or su in u:
            return s, "alias"
    for al in GPU_ALIASES.get(str(name).strip().upper(), []):  # 3) 别名表
        na = _norm_gpu(al)
        if na in ups:
            return supported[ups.index(na)], "alias"
    close = difflib.get_close_matches(u, ups, n=1, cutoff=0.7)  # 4) 近似
    if close:
        return supported[ups.index(close[0])], "fuzzy"
    return name, "none"


def resolve_provision_gpus(cfg):
    """启动抢占前的型号解析：拉服务端列表，把 provision.gpus 逐个解析成
    服务端在用的名称（gpu_rounds 键随迁），并写 gpu_types_cache.json。
    返回 (生效 provision 段, supported 列表或 None, 日志 notes)。
    查询失败 fail-open：provision 原样返回。"""
    p = dict(cfg.get("provision") or {})
    supported = fetch_supported_gpus(cfg)
    notes = []
    if not supported:
        return p, None, ["服务端 GPU 列表查询失败，按配置原样抢占（fail-open）"]
    gpus_str = str(p.get("gpus") or "G4,H100")
    base = [g.strip() for g in gpus_str.split(",") if g.strip()]
    resolved, mapping = [], {}
    for g in base:
        r, how = resolve_gpu_name(g, supported)
        mapping[g] = r
        resolved.append(r)
        if how == "exact":
            continue
        if how == "none":
            notes.append("服务端列表未收录 %s（当前支持: %s），按原样传递"
                         "（colab new 可能报错；对着列表改 provision.gpus 即可）"
                         % (g, ", ".join(supported)))
        else:
            notes.append("GPU 型号%s匹配: 配置 %s -> 服务端 %s"
                         % ("别名" if how == "alias" else "近似", g, r))
    p["gpus"] = ",".join(resolved) if resolved else gpus_str
    rounds = p.get("gpu_rounds")
    if isinstance(rounds, dict) and rounds:
        map_up = {_norm_gpu(k): v for k, v in mapping.items()}
        p["gpu_rounds"] = {map_up.get(_norm_gpu(k), str(k).strip()): v
                           for k, v in rounds.items()}
    write_gpu_cache(supported, mapping)
    return p, supported, notes


def write_gpu_cache(supported, mapping):
    """服务端型号列表 + 配置映射写进 gpu_types_cache.json，
    保活脚本 gpu_targets 据此匹配改名后的 Hardware 字段。"""
    if not supported:
        return
    try:
        ka.GPU_CACHE.write_text(json.dumps({
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "supported": supported,
            "resolved": mapping or {},
        }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        pass


def _resolve_deploy_session(cfg, explicit_session=None):
    """解析部署目标会话，返回 (session_name, err_msg)。
    若目标会话是网页端/其他设备创建的孤儿会话 (`?`)，先自动收编进本地 sessions.json，
    避免后续 `colab upload/exec -s ?` 报错 Session '?' not found。"""
    active = ka.list_sessions(cfg)
    if active is not None and not active:
        return None, "当前账号无活跃 Colab 会话，请先双击「00抢占实例.bat」抢占实例。"

    sess = (explicit_session or "").strip()
    if not sess:
        sd = state_dir(cfg)
        sf = sd / "success.json"
        if sf.exists():
            try:
                sj = json.loads(sf.read_text(encoding="utf-8-sig"))
                sess = str((sj.get("session") or {}).get("name") or "").strip()
            except (OSError, ValueError):
                pass
    if not sess or sess == "?":
        sess = str(cfg.get("session") or "auto-g4").strip()

    if active:
        names = [a[0] for a in active]
        if sess not in names:
            tg = ka.gpu_targets(cfg)
            picked_tuple = next((a for a in active if a[1] in tg), active[0])
            p_name, p_hw, p_ep = picked_tuple
            if p_name in ("", "?"):
                prefix = str(((cfg.get("provision") or {}).get("session_prefix")) or "auto").strip() or "auto"
                desired = f"{prefix}-{str(p_hw or 'gpu').lower()}"
                adopted = (
                    ka.adopt_orphan_session(cfg, p_ep, desired)
                    if hasattr(ka, "adopt_orphan_session")
                    else None
                )
                if adopted:
                    wlog("deploy 已自动收编孤儿会话 %s (%s) -> %s" % (p_ep, p_hw, adopted))
                    sess = adopted
                else:
                    return (
                        None,
                        "检测到未收编的孤儿实例 (%s: %s) 且自动收编失败，请先点击「释放」销毁该实例后再重新抢占。"
                        % (p_hw, p_ep),
                    )
            else:
                wlog("deploy 会话自动跟随: %s 不在活跃列表，改用 %s" % (sess, p_name))
                sess = p_name
    return sess, ""


def _is_instance_already_serving(cfg, session):
    """用于 already_active 场景防误中断：检查实例是否已在正常提供模型服务。"""
    tmp_cfg = dict(cfg)
    tmp_cfg["session"] = session
    st, detail = ka.get_status(tmp_cfg)
    if st == "BUSY":
        return True, "内核处于 BUSY (%s)，保留现有运行中实例不重复部署" % detail
    local_port = 18080
    try:
        raw = json.loads(ka.CONFIG_FILE.read_text(encoding="utf-8-sig"))
        local_port = int(raw.get("local_port") or 18080)
    except (OSError, ValueError):
        pass
    gw_enabled = _gateway_enabled(cfg)
    if gw_enabled:
        probe = (
            "%%bash\n"
            "curl -sf http://127.0.0.1:%d/health >/dev/null "
            "&& pgrep -f 'colabtun@' >/dev/null "
            "&& echo '__ALREADY_SERVING__'\n" % local_port
        )
    else:
        probe = (
            "%%bash\n"
            "curl -sf http://127.0.0.1:%d/health >/dev/null "
            "&& pgrep -f 'cloudflared' >/dev/null "
            "&& echo '__ALREADY_SERVING__'\n" % local_port
        )
    rc, out = ka.run_colab(["exec", "-s", session, "--timeout", "20"], cfg, stdin_text=probe, timeout=30)
    if rc == 0 and "__ALREADY_SERVING__" in out:
        return True, "实例已有健康的 llama-server 与公网通道，跳过重复部署"
    return False, ""


TRANSIENT_DEPLOY_ERR_PATTERNS = (
    "websocketconnectionclosedexception",
    "socket is already closed",
    "connection was lost",
    "connectionreseterror",
    "connection reset by peer",
    "brokenpipeerror",
    "remotedisconnected",
    "connectionabortederror",
    "eof occurred in violation of protocol",
    "sslerror",
    "proxyerror",
    "temporary failure in name resolution",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "connection closed",
    "timed out",
    "[watchdog]",
    "[stall]",
)

_DEPLOY_FATAL_LINE_RE = re.compile(
    r"(?:runtimeerror:\s*connection\s+was\s+lost|"
    r"websocketconnectionclosedexception|connectionreseterror|connectionabortederror|"
    r"remotedisconnected|brokenpipeerror|proxyerror|sslerror|"
    r"readtimeout|connecttimeout|socket\s+is\s+already\s+closed)",
    re.IGNORECASE,
)


def _is_transient_deploy_error(text):
    low = str(text or "").lower()
    return any(pat in low for pat in TRANSIENT_DEPLOY_ERR_PATTERNS)


def _session_still_alive(cfg, sess):
    """核验远端 Colab 会话是否仍存活；查询接口失败时 fail-open 返回 True 以便重试。"""
    active = ka.list_sessions(cfg)
    if active is None:
        return True
    return any(str(s[0]) == str(sess) for s in active)


def _exec_deploy_script(
    cfg,
    session,
    deploy_script,
    deploy_log_path,
    echo=True,
    timeout=1200,
    *,
    zombie_grace_s=10.0,
    startup_stall_s=180.0,
):
    """执行 deploy_qwen4.py，非阻塞读取输出并写入 state/deploy.log。

    关键防护：
    1. 使用独立读线程 + queue.Queue 轮询，彻底避免 `for line in proc.stdout:` 在子进程静默时
       永远卡死导致总超时失效；
    2. `colab-cli` 在 WS 握手超 10s 抛出 `RuntimeError: Connection was lost.` 后，其后台
       `jupyter_kernel_client` 非 daemon WS 线程可能泄漏使 `colab.exe` 僵死不退；检测到致命断连
       报错且持续 `zombie_grace_s` 秒无新输出时立即树杀，让外层重试逻辑秒级接管；
    3. 若超过 `startup_stall_s` 秒未见部署脚本启动横幅 (`=== [`)，判定为内核阻塞/握手卡死并树杀重试。
    """
    cmd = ([cfg["colab_exe"]] + ka.base_args(cfg)
           + ["exec", "-s", session, "--timeout", "900", "-f", str(deploy_script)])
    env = ka.colab_subprocess_env(cfg)
    env["PYTHONUNBUFFERED"] = "1"
    env["_TYPER_STANDARD_TRACEBACK"] = "1"
    env["RICH_DISABLE"] = "1"
    deploy_log_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    with open(deploy_log_path, "w", encoding="utf-8") as lf:
        lf.write("[%s] CMD: %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), " ".join(cmd)))
        lf.flush()
        hide_kw = ka._no_window_kwargs() if (not echo or getattr(sys, "frozen", False)) else {}
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(deploy_script.parent),
            env=env,
            **hide_kw,
        )
        assert proc.stdout is not None
        line_q = queue.Queue()

        def _pump():
            try:
                for raw_ln in proc.stdout:
                    line_q.put(raw_ln)
            except Exception:
                pass
            finally:
                line_q.put(None)

        reader = threading.Thread(target=_pump, name="deploy-stdout-pump", daemon=True)
        reader.start()

        last_line_ts = t0
        fatal_err_ts = None
        saw_deploy_banner = False
        eof = False
        try:
            while not eof:
                try:
                    item = line_q.get(timeout=1.0)
                except queue.Empty:
                    item = False

                now_m = time.monotonic()
                if item is None:
                    eof = True
                    break
                if item is not False:
                    last_line_ts = now_m
                    lf.write(item)
                    lf.flush()
                    if echo:
                        try:
                            print(item, end="", flush=True)
                        except Exception:
                            pass
                    if "=== [" in item or "=== DEPLOY_RESULT_JSON" in item:
                        saw_deploy_banner = True
                        fatal_err_ts = None
                    elif _DEPLOY_FATAL_LINE_RE.search(item):
                        if fatal_err_ts is None:
                            fatal_err_ts = now_m

                if (now_m - t0) > timeout:
                    ka.kill_pid(proc.pid, tree=True)
                    lf.write("\n[TIMEOUT] deploy_qwen4.py exceeded %ds\n" % timeout)
                    lf.flush()
                    return -1

                if fatal_err_ts is not None and (now_m - last_line_ts) >= zombie_grace_s:
                    if proc.poll() is None:
                        ka.kill_pid(proc.pid, tree=True)
                        lf.write(
                            "\n[WATCHDOG] colab.exe printed fatal connection error and remained silent "
                            "for %.1fs (leaked WS thread); force-killed PID %d for auto-retry\n"
                            % (now_m - last_line_ts, proc.pid)
                        )
                        lf.flush()
                        return -3

                if (
                    startup_stall_s > 0
                    and not saw_deploy_banner
                    and (now_m - t0) >= startup_stall_s
                    and (now_m - last_line_ts) >= min(90.0, startup_stall_s * 0.5)
                ):
                    ka.kill_pid(proc.pid, tree=True)
                    lf.write(
                        "\n[STALL] deploy_qwen4.py produced no startup banner after %.0fs "
                        "(kernel busy or WS stalled); force-killed PID %d for auto-retry\n"
                        % (now_m - t0, proc.pid)
                    )
                    lf.flush()
                    return -4

            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                ka.kill_pid(proc.pid, tree=True)
                lf.write("\n[WATCHDOG] colab.exe failed to exit after stdout EOF; force-killed PID %d\n" % proc.pid)
                lf.flush()
                return -3
            return proc.returncode
        except Exception as e:
            ka.kill_pid(proc.pid, tree=True)
            lf.write("\n[ERROR] %s: %s\n" % (type(e).__name__, e))
            lf.flush()
            return -2


def run_deploy(
    cfg,
    session=None,
    *,
    skip_if_serving=False,
    no_fixed_key=False,
    auto_keepalive=None,
    sync_ccswitch=None,
    echo=True,
):
    """一键部署模型 + 推送多机端口池隧道接入 dreammeet 网关 + 可选同步 CC Switch 与启动保活。
    返回 (ok: bool, info: dict)。"""
    def _emit(msg):
        if echo:
            print(msg, flush=True)
        wlog(msg)

    prov_dir = Path(cfg["provisioner_dir"])
    sd = state_dir(cfg)
    sd.mkdir(parents=True, exist_ok=True)
    deploy_script = prov_dir / "deploy_qwen4.py"
    if not deploy_script.exists():
        msg = "找不到部署脚本: %s" % deploy_script
        _emit("ERR " + msg)
        return False, {"error": msg}

    sess, err = _resolve_deploy_session(cfg, session)
    if not sess:
        _emit("ERR " + err)
        return False, {"error": err}

    if auto_keepalive is None:
        auto_keepalive = _prov_bool(cfg, "auto_keepalive", True)
    if sync_ccswitch is None:
        sync_ccswitch = _prov_bool(cfg, "sync_ccswitch", True)

    gw_enabled = _gateway_enabled(cfg)
    mode_label = "接入多节点负载均衡网关" if gw_enabled else "单机直连模式（Cloudflare 隧道，免 VPS）"
    deploy_started_at = round(time.time(), 1)
    _write_pipeline_status(
        cfg,
        "deploying",
        session=sess,
        deploy_stage="init",
        deploy_started_at=deploy_started_at,
        deploy_pid=os.getpid(),
    )
    _emit("=== 开始一键部署（%s | session=%s, proxy=%s） ==="
          % (mode_label, sess, cfg.get("proxy_desc", "?")))

    if skip_if_serving:
        serving, reason = _is_instance_already_serving(cfg, sess)
        if serving:
            _emit("SKIP 自动部署: %s" % reason)
            if auto_keepalive:
                ka.cmd_start()
                wlog("自动保活已确认运行")
            return True, {"session": sess, "skipped": True, "reason": reason}

    # 1. 生成隔离的每账号 deploy_config.json（避免多账号并发部署互相覆盖共享 provisioner/config.json）
    changed = sync_provisioner_config(quiet=True)
    if changed:
        _emit("已同步 provisioner config.json: %s" % ", ".join(changed))
    pv_cfg_p = prov_dir / "config.json"
    deploy_cfg_p = sd / "deploy_config.json"
    try:
        pv_data = json.loads(pv_cfg_p.read_text(encoding="utf-8-sig")) if pv_cfg_p.exists() else {}
        acct_info = ka.detect_colab_account(cfg)
        acct_email = str(cfg.get("colab_account") or acct_info.get("email") or "").strip()
        if acct_email:
            pv_data["colab_account"] = acct_email
        if cfg.get("node_label"):
            pv_data["node_label"] = str(cfg["node_label"]).strip()
        deploy_cfg_p.write_text(json.dumps(pv_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        deploy_cfg_p = pv_cfg_p

    # 2. 若本机自己挂了保活流，先临时释放内核，避免 colab exec 排队卡死
    paused_stream = False
    old_sid = ka.stream_pid()
    if old_sid:
        ka.kill_stream()
        paused_stream = True
        _emit("已临时停止本机保活流 (PID %d) 以释放内核执行部署，完成后自动恢复" % old_sid)
        time.sleep(2)
    if not skip_if_serving:
        tmp_cfg = dict(cfg)
        tmp_cfg["session"] = sess
        rst, _ = ka.get_remote_kernel_status(tmp_cfg)
        if rst == "BUSY":
            if ka.interrupt_remote_kernel(tmp_cfg):
                paused_stream = True
                _emit("检测到远端内核被旧持久 cell 占用，已发送中断信号释放内核执行部署")
                time.sleep(2)

    # 3. 准备并上传固定 API Key + 隧道密钥/脚本 + deploy_qwen4.py
    uploads = []
    fixed_key_path = sd / "fixed_api_key.txt"
    if not no_fixed_key:
        if cfg.get("api_key"):
            fixed_key_path.write_text(str(cfg["api_key"]).strip(), encoding="utf-8")
        if fixed_key_path.exists():
            uploads.append((fixed_key_path, "/content/qwen4_api_key.txt", "统一 API Key"))

    cfg_json = deploy_cfg_p if deploy_cfg_p.exists() else (prov_dir / "config.json")
    if cfg_json.exists():
        uploads.append((cfg_json, "/content/config.json", "部署与模式配置"))

    # 单机模式不需要 VPS SSH 密钥；多节点网关模式需上传隧道私钥与脚本
    if gw_enabled:
        for rel, remote, desc in (
            (Path("keys") / "colab_sg_tunnel_ed25519", "/content/.colab_sg_tunnel_ed25519", "SSH 隧道私钥"),
            (Path("keys") / "sg_known_hosts", "/content/.sg_known_hosts", "VPS 主机指纹"),
            (Path("start_sg_tunnel.sh"), "/content/start_sg_tunnel.sh", "端口池隧道脚本"),
        ):
            lp = prov_dir / rel
            if not lp.exists():
                msg = (
                    "多节点网关模式缺少部署资产: %s（若暂未部署 VPS 网关，请在「参数与调优配置」关闭「启用多节点负载均衡网关」以使用单机直连模式）"
                    % lp
                )
                _emit("ERR " + msg)
                return False, {"error": msg}
            uploads.append((lp, remote, desc))
    else:
        _emit("单机直连模式（gateway_enabled=false）：跳过 VPS SSH 隧道密钥，将通过 Cloudflare Quick Tunnel 暴露公网 API。")

    dep_lp = prov_dir / "deploy_qwen4.py"
    if not dep_lp.exists():
        msg = "缺少必需部署资产: %s" % dep_lp
        _emit("ERR " + msg)
        return False, {"error": msg}
    uploads.append((dep_lp, "/content/deploy_qwen4.py", "无头部署脚本"))

    _write_pipeline_status(
        cfg,
        "deploying",
        session=sess,
        deploy_stage="upload",
        deploy_started_at=deploy_started_at,
        deploy_pid=os.getpid(),
    )
    _emit("[1/4] 上传配置、统一 API Key、隧道脚本与部署程序 (%d 项)..." % len(uploads))
    for lp, remote, desc in uploads:
        if lp.suffix == ".sh":
            try:
                raw_sh = lp.read_bytes()
                if b"\r\n" in raw_sh:
                    lp.write_bytes(raw_sh.replace(b"\r\n", b"\n"))
            except OSError:
                pass
        rc = 1
        out = ""
        for up_try in range(1, 4):
            rc, out = ka.run_colab(["upload", "-s", sess, str(lp), remote], cfg, timeout=60)
            if rc == 0:
                break
            if up_try < 3 and _session_still_alive(cfg, sess):
                _emit("WARN 上传 [%s] 失败 (rc=%s)，4s 后进行第 %d/3 次重试..." % (desc, rc, up_try + 1))
                time.sleep(4)
            else:
                break
        if rc != 0:
            msg = "上传失败 [%s -> %s]: rc=%s %s" % (desc, remote, rc, out[:200])
            _emit("ERR " + msg)
            return False, {"error": msg}

    # 4. 执行无头部署（编译/下载/启动 llama-server + 自动抢占 VPS 18080/18100-18199 隧道）
    deploy_log = sd / "deploy.log"
    _write_pipeline_status(
        cfg,
        "deploying",
        session=sess,
        deploy_stage="run_script",
        deploy_started_at=deploy_started_at,
        deploy_pid=os.getpid(),
    )
    _emit("[2/4] 执行 deploy_qwen4.py（首次约 5-8 分钟，热重启约 15-30 秒；日志见 state/deploy.log）...")
    max_exec_tries = 3
    rc = 1
    for exec_try in range(1, max_exec_tries + 1):
        # 二次确认内核空闲：防止 [1/4] 上传期间保活流或旧 cell 抢占内核导致 deploy 无限排队
        late_sid = ka.stream_pid()
        if late_sid:
            ka.kill_stream()
            paused_stream = True
            _emit("检测到上传期间保活流 (PID %d) 重新挂起，已再次暂停以释放内核" % late_sid)
            time.sleep(2)
        tmp_cfg = dict(cfg)
        tmp_cfg["session"] = sess
        rst_pre, _ = ka.get_remote_kernel_status(tmp_cfg)
        if rst_pre == "BUSY":
            if ka.interrupt_remote_kernel(tmp_cfg):
                paused_stream = True
                _emit("执行前检测到远端内核 BUSY，已中断占用 cell 释放内核")
                time.sleep(2)
        rc = _exec_deploy_script(cfg, sess, deploy_script, deploy_log, echo=echo, timeout=1200)
        if rc == 0:
            break
        log_tail = ""
        try:
            if deploy_log.exists():
                log_tail = deploy_log.read_text(encoding="utf-8", errors="replace")[-3000:]
        except OSError:
            pass
        if exec_try < max_exec_tries and _is_transient_deploy_error(log_tail):
            if not _session_still_alive(cfg, sess):
                _emit("ERR 远端会话 %s 已消失，中止部署重试" % sess)
                break
            _emit("WARN deploy_qwen4.py 遇瞬时连接中断 (rc=%s)，6s 后自动重试 (第 %d/%d 次)..." % (rc, exec_try + 1, max_exec_tries))
            tmp_cfg = dict(cfg)
            tmp_cfg["session"] = sess
            rst, _ = ka.get_remote_kernel_status(tmp_cfg)
            if rst == "BUSY":
                ka.interrupt_remote_kernel(tmp_cfg)
            time.sleep(6)
            continue
        break
    if rc != 0:
        msg = "deploy_qwen4.py 执行失败 (rc=%s)，详见 %s" % (rc, deploy_log)
        _emit("ERR " + msg)
        return False, {"error": msg, "rc": rc}

    # 5. 拉取 deploy_result.json 并核验入池 / 单机公网入口
    _write_pipeline_status(
        cfg,
        "deploying",
        session=sess,
        deploy_stage="verify",
        deploy_started_at=deploy_started_at,
        deploy_pid=os.getpid(),
    )
    _emit("[3/4] 拉取部署结果并核验公网入口状态...")
    result_path = sd / "deploy_result.json"
    rc_dl, out_dl = ka.run_colab(["download", "-s", sess, "/content/deploy_result.json", str(result_path)], cfg, timeout=45)
    if rc_dl != 0:
        _emit("WARN 拉取 deploy_result.json 失败: rc=%s %s" % (rc_dl, out_dl[:160]))

    claimed_port = ""
    gw_ok = False
    gw_nodes = 0
    node_registered = False
    standalone_url = ""

    if gw_enabled:
        port_file = sd / "sg-tunnel.port"
        rc_p, _ = ka.run_colab(["download", "-s", sess, "/content/sg-tunnel.port", str(port_file)], cfg, timeout=25)
        if rc_p == 0 and port_file.exists():
            claimed_port = port_file.read_text(encoding="utf-8", errors="ignore").strip()

        # 等待网关 5s 探活周期发现新端口（最多轮询 4 次 × 4s）
        for attempt in range(4):
            st_gw, data_gw = fetch_gateway_status(cfg, timeout=10)
            if st_gw == 200 and isinstance(data_gw, dict):
                gw_ok = True
                gw_nodes = int(data_gw.get("healthy_nodes") or 0)
                target_id = ("127.0.0.1:%s" % claimed_port) if claimed_port else ""
                if target_id:
                    node_registered = any(
                        n.get("id") == target_id and n.get("healthy")
                        for n in (data_gw.get("nodes") or [])
                    )
                else:
                    node_registered = False
                if node_registered:
                    break
            if attempt < 3:
                time.sleep(4)

        _emit("网关核验: %s | 抢占端口=%s | 本节点入池=%s | 当前总活跃节点=%d"
              % (_sg_fixed_url(cfg), claimed_port or "未知",
                 "已上线" if node_registered else ("隧道未绑定端口" if not claimed_port else ("待探活" if gw_ok else "查询失败")), gw_nodes))
        if gw_ok and not node_registered and not claimed_port:
            msg = "模型部署已结束但 SSH 反向隧道未成功绑定网关端口，节点未入池"
            _emit("ERR " + msg)
            return False, {"error": msg, "session": sess, "claimed_port": "", "node_registered": False, "healthy_nodes": gw_nodes}
    else:
        if result_path.exists():
            try:
                dep = json.loads(result_path.read_text(encoding="utf-8-sig"))
                standalone_url = str(dep.get("public_url") or dep.get("cloudflare_url") or "")
            except (OSError, ValueError):
                pass
        _emit("单机直连核验: 公网入口=%s（可在控制台节点卡片直接复制 OpenAI / Anthropic 地址与 API Key）"
              % (standalone_url or "未获取"))

    # 6. 可选同步 CC Switch
    _write_pipeline_status(
        cfg,
        "deploying",
        session=sess,
        deploy_stage="sync",
        deploy_started_at=deploy_started_at,
        deploy_pid=os.getpid(),
    )
    cc_synced = False
    cc_db = Path.home() / ".cc-switch" / "cc-switch.db"
    sync_script = prov_dir / "sync_ccswitch.py"
    if sync_ccswitch and cc_db.exists() and result_path.exists() and sync_script.exists():
        _emit("[4/4] 检测到 CC Switch 数据库，正在同步配置...")
        if getattr(sys, "frozen", False):
            cc_cmd = [sys.executable, "--worker", "sync_ccswitch"]
        else:
            cc_cmd = [sys.executable, str(sync_script)]
        cc_env = os.environ.copy()
        cc_env["QWEN4_DEPLOY_RESULT_JSON"] = str(result_path)
        if cfg_json.exists():
            cc_env["QWEN4_DEPLOY_CONFIG_JSON"] = str(cfg_json)
        p_cc = subprocess.run(cc_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=cc_env, **ka._no_window_kwargs())
        if p_cc.returncode == 0:
            cc_synced = True
            _emit("OK CC Switch 同步完成。")
        else:
            _emit("WARN CC Switch 同步返回 rc=%s: %s" % (p_cc.returncode, (p_cc.stdout + p_cc.stderr)[:200]))
    else:
        _emit("[4/4] 跳过 CC Switch 同步。")

    # 7. 自动启动/立即挂接持久保活流（消除部署完成后等待下轮巡检的 IDLE 空窗）
    if auto_keepalive or paused_stream:
        if ka.get_pid() is None:
            ka.cmd_start()
            wlog("已自动启动保活循环")
        elif paused_stream or ka.stream_pid() is None:
            new_cfg = ka.load_config()
            new_cfg["session"] = sess
            sid, sdesc = ka.attach_stream(new_cfg)
            _emit("已立即挂接持久保活流: %s" % sdesc)

    if gw_enabled:
        _emit("=== 部署并接入 dreammeet 网关完成 (session=%s, port=%s) ===" % (sess, claimed_port or "?"))
    else:
        _emit("=== 单机直连部署完成 (session=%s, url=%s) ===" % (sess, standalone_url or "待刷新"))
    return True, {
        "session": sess,
        "mode": "gateway" if gw_enabled else "standalone",
        "claimed_port": claimed_port,
        "node_registered": node_registered,
        "healthy_nodes": gw_nodes,
        "cloudflare_url": standalone_url,
        "standalone_ready": bool(standalone_url) if not gw_enabled else False,
        "cc_synced": cc_synced,
    }


def cmd_deploy(cfg, extra_args=None):
    extra = list(extra_args or [])
    sess = None
    no_fixed_key = False
    auto_ka = None
    sync_cc = None
    i = 0
    while i < len(extra):
        a = extra[i]
        if a in ("-s", "--session") and i + 1 < len(extra):
            sess = extra[i + 1]
            i += 2
        elif a == "--no-fixed-key":
            no_fixed_key = True
            i += 1
        elif a == "--no-keepalive":
            auto_ka = False
            i += 1
        elif a == "--no-sync-ccswitch":
            sync_cc = False
            i += 1
        else:
            i += 1
    ok, info = run_deploy(
        cfg,
        session=sess,
        skip_if_serving=False,
        no_fixed_key=no_fixed_key,
        auto_keepalive=auto_ka,
        sync_ccswitch=sync_cc,
        echo=True,
    )
    if ok:
        if info.get("mode") == "standalone":
            _write_pipeline_status(
                cfg,
                "done",
                mode="standalone",
                session=info.get("session") or sess or "",
                cloudflare_url=info.get("cloudflare_url", ""),
                standalone_ready=bool(info.get("standalone_ready")),
            )
        else:
            _write_pipeline_status(
                cfg,
                "done",
                mode="gateway",
                session=info.get("session") or sess or "",
                claimed_port=info.get("claimed_port", ""),
                node_registered=bool(info.get("node_registered")),
                healthy_nodes=info.get("healthy_nodes", 0),
            )
    else:
        _write_pipeline_status(
            cfg,
            "deploy_failed",
            session=sess or "",
            error=info.get("error", ""),
        )
        sys.exit(1)


def _run_pipeline(cfg, extra_args=None):
    """后台全自动流水线监督进程：抢占 -> (成功后) 自动部署+入池 -> 自动启动保活。"""
    extra = list(extra_args or [])
    eff_gpus = None
    i = 0
    while i < len(extra):
        if extra[i] == "--eff-gpus" and i + 1 < len(extra):
            eff_gpus = extra[i + 1]
            i += 2
        else:
            i += 1

    WRAPPER_PID.write_text(str(os.getpid()), encoding="utf-8")
    sd = state_dir(cfg)
    sd.mkdir(parents=True, exist_ok=True)
    script = Path(cfg["provisioner_dir"]) / PROVISIONER_SCRIPT
    eff_prov = dict(cfg.get("provision") or {})
    if eff_gpus:
        eff_prov["gpus"] = eff_gpus
        eff_prov.pop("gpu_rounds", None)
    args = build_args(cfg, eff_prov)

    env = ka.colab_subprocess_env(cfg)
    out_log = sd / "provisioner.out.log"
    if getattr(sys, "frozen", False):
        prov_cmd = [sys.executable, "--worker", "provisioner"] + args[1:]
    else:
        py_exe = ka._sibling_venv_python(cfg) if hasattr(ka, "_sibling_venv_python") else None
        prov_cmd = [py_exe or sys.executable] + args

    try:
        _write_pipeline_status(cfg, "provisioning", gpus=_format_gpu_spec(eff_prov))
        with open(out_log, "a", encoding="utf-8") as fo:
            proc = subprocess.Popen(
                prov_cmd, cwd=str(script.parent),
                stdin=subprocess.DEVNULL, stdout=fo, stderr=subprocess.STDOUT,
                env=env, **ka._no_window_kwargs())
            rc = proc.wait()

        stop_f = sd / "STOP"
        success_f = sd / "success.json"
        if rc != 0 or stop_f.exists() or not success_f.exists():
            prov_state = ""
            prov_err = ""
            try:
                st_f = sd / "status.json"
                if st_f.exists():
                    st_data = json.loads(st_f.read_text(encoding="utf-8-sig"))
                    if isinstance(st_data, dict):
                        prov_state = str(st_data.get("state") or "")
                        prov_err = str(st_data.get("last_error") or "")[:300]
            except (OSError, ValueError):
                pass
            if stop_f.exists():
                phase = "stopped"
            elif prov_state == "blocked_auth":
                phase = "blocked_auth"
            elif prov_state == "blocked_cli_error":
                phase = "blocked_cli_error"
            elif prov_state == "blocked_session_limit":
                phase = "blocked_session_limit"
            elif rc != 0:
                phase = "failed"
            else:
                phase = "stopped"
            err_note = (" | " + prov_err[:200]) if prov_err else ""
            wlog("流水线在抢占阶段结束 (rc=%s, phase=%s)%s，不触发自动部署" % (rc, phase, err_note))
            _write_pipeline_status(cfg, phase, provision_rc=rc, error=prov_err)
            return

        # 重读最新配置（允许用户在抢占等待期间随时修改 auto_deploy / auto_keepalive）
        fresh_cfg = ka.load_config()
        try:
            sj = json.loads(success_f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            sj = {}
        sess_name = str((sj.get("session") or {}).get("name") or fresh_cfg["session"])
        source = str(sj.get("source") or "")
        wlog("抢占成功 (session=%s, source=%s)" % (sess_name, source or "?"))

        auto_dep = _prov_bool(fresh_cfg, "auto_deploy", True)
        auto_ka = _prov_bool(fresh_cfg, "auto_keepalive", True)

        if auto_dep:
            _write_pipeline_status(cfg, "deploying", session=sess_name, source=source)
            ok, info = run_deploy(
                fresh_cfg,
                session=sess_name,
                skip_if_serving=(source == "already_active"),
                auto_keepalive=auto_ka,
                echo=False,
            )
            if ok:
                if info.get("mode") == "standalone":
                    _write_pipeline_status(
                        cfg,
                        "done",
                        mode="standalone",
                        session=sess_name,
                        cloudflare_url=info.get("cloudflare_url", ""),
                        standalone_ready=bool(info.get("standalone_ready")),
                    )
                else:
                    _write_pipeline_status(
                        cfg,
                        "done",
                        mode="gateway",
                        session=sess_name,
                        claimed_port=info.get("claimed_port", ""),
                        node_registered=bool(info.get("node_registered")),
                        healthy_nodes=info.get("healthy_nodes", 0),
                    )
            else:
                _write_pipeline_status(cfg, "deploy_failed", session=sess_name, error=info.get("error", ""))
        else:
            if auto_ka:
                _write_pipeline_status(cfg, "starting_keepalive", session=sess_name)
                ka.cmd_start()
                wlog("auto_deploy 已关闭，已自动启动保活循环")
            _write_pipeline_status(cfg, "done", session=sess_name, deployed=False)
    finally:
        try:
            if WRAPPER_PID.exists() and WRAPPER_PID.read_text(encoding="utf-8-sig").strip() == str(os.getpid()):
                WRAPPER_PID.unlink()
        except OSError:
            pass


def cmd_start(cfg):
    pid = provisioner_pid(cfg)
    wpid = wrapper_pid()
    if pid or wpid:
        ps = _read_pipeline_status(cfg) or {}
        phase = ps.get("phase") or ("provisioning" if pid else "running")
        print("抢占/部署流水线已在运行 (PID %d，阶段: %s)，已接续（不新开）。"
              "用「01查看抢占.bat」或 colab_provision.py status 跟踪进度。" % (pid or wpid, phase))
        return
    # v2.3: 每次启动都先拉服务端支持的 GPU 型号列表（colab new --help），
    # 把 provision.gpus 的配置名解析成服务端在用的名称（精确/别名/近似；
    # 查询失败 fail-open 原样传递），并写 gpu_types_cache.json 供保活匹配。
    eff_prov, supported, notes = resolve_provision_gpus(cfg)
    for n in notes:
        wlog("GPU 解析: %s" % n)
    if supported:
        wlog("服务端支持型号: %s" % ", ".join(supported))
    # 预检：已有目标 GPU 实例在跑 -> 跳过（不破坏现有实例）
    active = ka.list_sessions(cfg)
    found = None
    if active:
        tg = ka.gpu_targets(cfg)
        for s in active:
            if s[1] in tg:
                found = s
                break
    if found:
        name, hw, endpoint = found
        print("已有 %s 实例在运行: %s (%s)，无需抢占。" % (hw, name, endpoint))
        print("（如需对该实例部署/重连 dreammeet 网关：点「07一键部署并接入网关.bat」；"
              "要换新实例：先「99停止实例.bat」再抢，或直接「04收工抢占.bat」。）")
        wlog("start 跳过: 已有 %s 实例 %s (%s)" % (hw, name, endpoint))
        return
    script = Path(cfg["provisioner_dir"]) / PROVISIONER_SCRIPT
    if not script.exists():
        print("找不到抢占脚本: %s" % script)
        print("（换设备：把抢占器目录拷过来，或改 colab_config.json 的 "
              "provisioner_dir；保活不需要它也能跑）")
        sys.exit(2)
    stop_f = state_dir(cfg) / "STOP"
    if stop_f.exists():            # 清掉残留 STOP，否则起来就退出
        stop_f.unlink()
    # 无目标 GPU 在线且即将进入抢占：先停掉旧实例残留的空转保活，避免界面同时显示「抢占中」与「保活中」
    _cleanup_keepalive_before_release(reason="provision")
    changed = sync_provisioner_config(quiet=True)
    if changed:
        wlog("已同步 provisioner config.json: %s" % ", ".join(changed))

    gpu_spec = _format_gpu_spec(eff_prov)
    if getattr(sys, "frozen", False):
        launch_cmd = [sys.executable, "--worker", "provision", "_run_pipeline", "--eff-gpus", gpu_spec]
    else:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        launcher = str(pyw) if pyw.exists() else sys.executable
        launch_cmd = [launcher, str(SELF_SCRIPT), "_run_pipeline", "--eff-gpus", gpu_spec]
    pop_kw = {"cwd": str(WORK_DIR), "stdin": subprocess.DEVNULL,
              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    pop_kw.update(ka._detached_popen_kwargs())
    p = subprocess.Popen(launch_cmd, **pop_kw)
    WRAPPER_PID.write_text(str(p.pid), encoding="utf-8")

    auto_dep = _prov_bool(cfg, "auto_deploy", True)
    auto_ka = _prov_bool(cfg, "auto_keepalive", True)
    wlog("已启动全自动流水线 PID %d (proxy=%s, gpus=%s, auto_deploy=%s, auto_keepalive=%s)"
         % (p.pid, cfg.get("proxy_desc", "?"), gpu_spec, auto_dep, auto_ka))
    print("已启动抢占流水线 (PID %d)，轮询策略: %s。" % (p.pid, gpu_spec))
    steps_desc = ["抢占 GPU"]
    if auto_dep:
        steps_desc.append("自动部署并接入 dreammeet 网关")
    if auto_ka:
        steps_desc.append("自动启动持久保活")
    print("后续流程: %s。" % " -> ".join(steps_desc))
    print("进度用「01查看抢占.bat」或 python colab_provision.py status 查看。")


def cmd_stop(cfg):
    pid = provisioner_pid(cfg)
    wpid = wrapper_pid()
    stop_f = state_dir(cfg) / "STOP"
    if pid is None and wpid is None and not stop_f.exists():
        print("抢占/部署流水线未在运行。")
        return
    stop_f.parent.mkdir(parents=True, exist_ok=True)
    stop_f.write_text(datetime.now().isoformat(), encoding="utf-8")
    if pid or wpid:
        # 给它 10s 优雅退出（STOP 在 sleep 中每 0.5s 检查）；仍活着则树杀
        for _ in range(20):
            time.sleep(0.5)
            if provisioner_pid(cfg) is None and wrapper_pid() is None:
                break
        else:
            for target_pid in (pid, wpid):
                if target_pid and ka.pid_running(target_pid):
                    ka.kill_pid(target_pid, tree=True)
                    wlog("优雅停止超时，已树杀 PID %d" % target_pid)
    WRAPPER_PID.unlink(missing_ok=True)
    if stop_f.exists():
        stop_f.unlink()
    _write_pipeline_status(cfg, "stopped")
    pids_str = ", ".join(str(x) for x in (pid, wpid) if x)
    wlog("已发送停止%s" % (" (PID %s)" % pids_str if pids_str else ""))
    print("已停止。(STOP 文件已写入并清理；若抢占器正在 colab new 中，"
          "会在当前动作结束后退出。)")


def _format_log_line(line):
    marker = "If this is a newly entitled or first-time Colab account"
    idx = line.find(marker)
    if idx != -1:
        return line[:idx].rstrip() + " (Colab 暂无空闲库存，等待重试)"
    return line


def _render_provision_status_once(cfg, sess_cache=None, sess_ttl=30):
    pid = provisioner_pid(cfg)
    wpid = wrapper_pid()
    sd = state_dir(cfg)
    ps = _read_pipeline_status(cfg)
    print("抢占器进程: %s" % ("运行中 (PID %d)" % pid if pid else "未运行"))
    if wpid:
        print("流水线监督: 运行中 (PID %d，当前阶段: %s)" % (wpid, (ps or {}).get("phase", "?")))
    elif ps:
        extra = ""
        if ps.get("claimed_port"):
            extra += "，隧道端口 127.0.0.1:%s" % ps["claimed_port"]
        if ps.get("error"):
            extra += "，错误: %s" % str(ps["error"])[:120]
        print("流水线状态: %s (%s%s)" % (ps.get("phase", "?"), ps.get("updated_at", "?"), extra))
    print("")
    sp = sd / "status.json"
    if sp.exists():
        try:
            st = json.loads(sp.read_text(encoding="utf-8-sig"))
            print("上次运行状态 (status.json):")
            for k in ("state", "last_event", "attempt", "updated_at"):
                if k in st:
                    print("  %-10s = %s" % (k, st[k]))
            if st.get("gpu_schedule"):
                print("  gpu_schedule = %s" % st["gpu_schedule"])
            elif st.get("target_gpus"):
                print("  target_gpus = %s" % st["target_gpus"])
            sess = st.get("session") or {}
            if sess.get("name"):
                print("  session    = %s (%s)"
                      % (sess.get("name"), sess.get("hardware", "?")))
        except (OSError, ValueError):
            print("(status.json 读取失败)")
    else:
        print("(暂无 status.json)")
    print("")
    if (ps or {}).get("phase") == "deploying" and (sd / "deploy.log").exists():
        dlines = (sd / "deploy.log").read_text(encoding="utf-8", errors="replace").splitlines()
        print("== 部署实时日志 deploy.log (最后 8 行) ==")
        print("\n".join(dlines[-8:]) if dlines else "(等待输出...)")
        print("")
    log_name = "provisioner.log" if (sd / "provisioner.log").exists() else "provisioner.out.log"
    lf = sd / log_name
    if lf.exists():
        lines = lf.read_text(encoding="utf-8", errors="replace").splitlines()
        print("== %s (最后 6 行) ==" % log_name)
        print("\n".join(_format_log_line(x) for x in lines[-6:]) if lines else "(空)")
        print("")
    if WRAPPER_LOG.exists():
        lines = WRAPPER_LOG.read_text(encoding="utf-8").splitlines()
        print("== 包装日志 colab_provision.log (最后 5 行) ==")
        print("\n".join(lines[-5:]) if lines else "(空)")
        print("")
    print("当前 Colab 会话状态:")
    now = time.monotonic()
    if sess_cache is not None and sess_cache.get("lines") and (now - sess_cache.get("ts", 0.0)) < sess_ttl:
        for ln in sess_cache["lines"]:
            print(ln)
        print("  (会话缓存，每 %ds 查询一次 Google API)" % sess_ttl)
    else:
        out_lines = []
        try:
            rc, out = ka.run_colab(["sessions"], cfg)
            if rc != 0:
                out_lines.append("  查询失败: rc=%s %s" % (rc, out[:180]))
            elif "No active sessions found" in out or not out.strip():
                if pid:
                    out_lines.append("  暂无活跃会话（抢占器正在运行，等待分配 GPU）")
                else:
                    out_lines.append("  暂无活跃会话")
            else:
                for line in out.splitlines():
                    if line.strip():
                        out_lines.append("  " + line.strip())
        except Exception as e:
            out_lines.append("  查询失败: %s: %s" % (type(e).__name__, e))
        for ln in out_lines:
            print(ln)
        if sess_cache is not None:
            sess_cache["lines"] = out_lines
            sess_cache["ts"] = now

    print("")
    if ka.GPU_CACHE.exists():
        try:
            c = json.loads(ka.GPU_CACHE.read_text(encoding="utf-8-sig"))
            print("GPU 型号缓存 (%s): 服务端支持 = %s"
                  % (c.get("fetched_at", "?"),
                     ", ".join(c.get("supported") or [])))
            if c.get("resolved"):
                print("  配置映射 = %s"
                      % ", ".join("%s -> %s" % (k, v)
                                  for k, v in c["resolved"].items()))
        except (OSError, ValueError):
            pass
    else:
        print("GPU 型号缓存: 无（点一次「00抢占实例.bat」即刷新）")
    print("")
    _print_gateway_summary(cfg, compact=True)


def cmd_status(cfg, extra_args=None):
    interval = ka.parse_watch_interval(extra_args, default_interval=5)
    if interval is None:
        _render_provision_status_once(cfg)
        return
    sess_cache = {}
    ka.run_watch_loop(
        "Qwen4 抢占与部署实时监控",
        lambda _tick: _render_provision_status_once(ka.load_config(), sess_cache=sess_cache, sess_ttl=30),
        interval_s=interval,
    )


SYNC_KEYS = ("colab_exe", "colab_account", "node_label", "gateway_enabled", "sg_fixed_url", "sg_openai_base_url", "sg_tunnel_host",
             "sg_tunnel_user", "sg_tunnel_port", "sg_tunnel_port_pool", "local_port")


def sync_provisioner_config(quiet=False):
    r"""把 colab_config.json 的共享键同步进 provisioner_dir\config.json，
    让共享配置成为唯一编辑入口（换域名/隧道/抢占参数只改一处）。
    同步键：SYNC_KEYS + provision 段 + model->model_alias；
    抢占器独有键（hf_repo 等）保留不动。返回变化键列表；读失败返回 None。"""
    try:
        raw = json.loads(ka.CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    cf = Path(ka.load_config()["provisioner_dir"]) / "config.json"
    try:
        data = (json.loads(cf.read_text(encoding="utf-8-sig"))
                if cf.exists() else {})
    except (OSError, ValueError):
        data = {}
    changed = []
    for k in SYNC_KEYS:
        if k in raw and raw[k] != data.get(k):
            data[k] = raw[k]
            changed.append(k)
    prov = raw.get("provision")
    if isinstance(prov, dict) and prov != data.get("provision"):
        data["provision"] = prov
        changed.append("provision")
    dep = raw.get("deploy")
    if isinstance(dep, dict) and dep != data.get("deploy"):
        data["deploy"] = dep
        changed.append("deploy")
    if raw.get("model") and raw["model"] != data.get("model_alias"):
        data["model_alias"] = raw["model"]
        changed.append("model_alias")
    if changed:
        try:
            cf.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                          encoding="utf-8")
        except OSError as e:
            if not quiet:
                print("同步写入失败 %s: %s" % (cf, e))
            return None
        if not quiet:
            print("已同步 -> %s: %s" % (cf, ", ".join(changed)))
    elif not quiet:
        print("配置一致，无需同步（%s）" % cf)
    return changed


def cmd_sync(cfg=None):
    sync_provisioner_config()


def _cleanup_keepalive_before_release(reason="release"):
    """释放实例或进入抢占前先干净停止本账号保活循环与 attach 流：
    - 移除 colab_keepalive.ENABLED，避免 2 分钟自动守护在无实例/抢占期间把空转保活重新拉起；
    - 终止保活循环与保活流并清理 PID 文件；
    - 清除 STOP 标记（不写永久手动停止锁），以便抢占部署完成后自动保活可正常重新拉起。"""
    try:
        (ka.HERE / "colab_keepalive.ENABLED").unlink(missing_ok=True)
    except OSError:
        pass
    kpid = ka.get_pid()
    if kpid:
        ka.kill_pid(kpid, tree=True)
        wlog("%s: 已停止保活循环 PID %d" % (reason, kpid))
    ka.PID_FILE.unlink(missing_ok=True)
    spid = ka.kill_stream()
    if spid:
        wlog("%s: 已停止保活流 PID %d" % (reason, spid))
    ka.STOP_FILE.unlink(missing_ok=True)


def _clear_stale_deploy_state(cfg):
    """归档后清理旧部署记录，让控制台立即切换为空闲/重新抢占状态。"""
    sd = state_dir(cfg)
    for name in ("success.json", "deploy_result.json"):
        f = sd / name
        if f.exists():
            try:
                f.unlink()
            except OSError:
                pass
    _write_pipeline_status(cfg, "idle")


def _stop_single_session_target(cfg, sess_name, endpoint=""):
    """终止单个远端会话：
    - 若是孤儿会话 (`?`)，优先传 `endpoint` 给 `colab stop -s <endpoint>`；
    - 若 `colab stop` 仍失败（如旧版 CLI 或 Windows `.lock` WinError 5）且已知 `endpoint`，
      自动走直连 `/tun/m/unassign/<endpoint>` 兜底，确保远端实例彻底释放。"""
    s_name = str(sess_name or "").strip()
    s_ep = str(endpoint or "").strip()
    target = s_ep if (s_name in ("", "?") and s_ep) else (s_name or s_ep)
    if not target or target == "?":
        return 1, "无法识别待释放会话标识（缺少会话名与 endpoint）"
    rc, out = ka.run_colab(["stop", "-s", target], cfg, timeout=90)
    if rc == 0:
        return 0, out
    if s_ep and hasattr(ka, "unassign_endpoint_via_direct_api"):
        ok_d, msg_d = ka.unassign_endpoint_via_direct_api(cfg, s_ep, timeout=30)
        if ok_d:
            return 0, (out + "\n" if out else "") + msg_d
        return rc, f"{out} | direct unassign fallback failed: {msg_d}".strip(" |")
    return rc, out


def cmd_stop_instance(cfg):
    """立即释放当前实例：先停本账号保活流 -> 终止远端 Colab 实例（兼容孤儿 `[?]`）-> 归档并清理旧部署状态。"""
    _cleanup_keepalive_before_release()
    sess = str(cfg.get("session") or "").strip()
    target_ep = ""
    active = ka.list_sessions(cfg)
    if active is not None:
        if not active:
            print("当前无活跃会话，无需停止。")
            wlog("stop-instance: 无活跃会话，跳过")
            archive_state(cfg)
            _clear_stale_deploy_state(cfg)
            return 0
        matched = next((a for a in active if a[0] == sess or (sess and a[2] == sess)), None)
        if matched is not None:
            sess, _hw, target_ep = matched
        else:
            picked_name, picked_hw, picked_ep = active[0]
            disp = picked_ep if picked_name in ("", "?") else picked_name
            if len(active) == 1:
                print("配置的会话 %s 不在活跃列表，接续停掉唯一活跃会话 %s (%s)。"
                      % (sess or "-", disp, picked_hw))
                wlog("stop-instance: 会话 %s 不在活跃列表，接续停 %s (%s)"
                     % (sess or "-", disp, picked_hw))
            else:
                all_disp = ", ".join(a[2] if a[0] in ("", "?") else a[0] for a in active)
                print("配置的会话 %s 不在活跃列表；改停首个活跃会话 %s（全部: %s）。"
                      % (sess or "-", disp, all_disp))
                wlog("stop-instance: 改停首个活跃会话 %s" % disp)
            sess, target_ep = picked_name, picked_ep
    archive_state(cfg)
    disp_target = target_ep if (sess in ("", "?") and target_ep) else (sess or target_ep)
    print("释放实例: %s ..." % disp_target)
    rc, out = _stop_single_session_target(cfg, sess, target_ep)
    print(out or "(无输出)")
    wlog("stop-instance %s rc=%s %s"
         % (disp_target, rc, out[:200].replace("\n", " | ")))
    if rc == 0:
        _clear_stale_deploy_state(cfg)
        # Clear stale blocked_session_limit marker once the occupying instance is released
        st_p = state_dir(cfg) / "status.json"
        if st_p.exists():
            try:
                st_j = json.loads(st_p.read_text(encoding="utf-8-sig"))
                if isinstance(st_j, dict) and st_j.get("state") == "blocked_session_limit":
                    st_j["state"] = "idle"
                    st_j["last_error"] = ""
                    st_j["last_event"] = "占位实例已释放，可重新启动抢占"
                    st_p.write_text(json.dumps(st_j, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except (OSError, ValueError):
                pass
    return rc


def archive_state(cfg):
    """把 success/deploy_result/status 复制到 state/archive/<时间戳>/。
    对应 README「第 1 步：归档上次成功记录」，保留被停实例的历史。"""
    sd = state_dir(cfg)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    copied = []
    for name in ("success.json", "deploy_result.json", "status.json"):
        f = sd / name
        if f.exists():
            try:
                ad = sd / "archive" / stamp
                ad.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, ad / name)
                copied.append(name)
            except OSError:
                pass
    if copied:
        wlog("已归档上次记录 -> state/archive/%s (%s)" % (stamp, ", ".join(copied)))


def cmd_cleanup_keepalive(cfg=None):
    """异常止损/空转清理：停止本账号空转保活并移除 ENABLED 标记（不写永久 STOP 锁）。"""
    _cleanup_keepalive_before_release(reason="anomaly")
    print("已清理空转保活进程与 ENABLED 标记（保留自动保活能力）。")


def cmd_nightly(cfg):
    wlog("=== 释放并重抢流程: 停保活 + 归档 + 释放当前实例 + 启动新抢占 ===")
    cmd_stop_instance(cfg)
    time.sleep(2)
    # 复核远端会话是否彻底释放；若 Colab 释放延迟或存在多台/孤儿会话则逐个补停（兼容 `?` -> endpoint）
    left = ka.list_sessions(cfg)
    if left:
        for s_name, _hw, s_ep in left:
            disp = s_ep if (s_name in ("", "?") and s_ep) else s_name
            wlog("nightly: 检测到残留会话 %s，补执行 stop" % disp)
            rc_left, out_left = _stop_single_session_target(cfg, s_name, s_ep)
            wlog("nightly: 补停 %s rc=%s %s" % (disp, rc_left, out_left[:160].replace("\n", " | ")))
        time.sleep(2)
        left_after = ka.list_sessions(cfg)
        if left_after:
            rem_desc = ", ".join(f"{hw}:{ep}" for _n, hw, ep in left_after)
            msg = f"旧实例未能成功释放（仍在线: {rem_desc}），已中止重新抢占以避免触发 HTTP 412 死循环"
            wlog("ERR nightly: " + msg)
            print(msg, file=sys.stderr)
            _write_pipeline_status(cfg, "failed", error=msg)
            sys.exit(1)
    _clear_stale_deploy_state(cfg)
    cmd_start(cfg)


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
    handlers = {"start": cmd_start, "stop": cmd_stop, "status": cmd_status,
                "stop-instance": cmd_stop_instance, "nightly": cmd_nightly,
                "deploy": cmd_deploy, "gateway": cmd_gateway,
                "cleanup-keepalive": cmd_cleanup_keepalive,
                "_run_pipeline": _run_pipeline,
                "sync": cmd_sync, "config": ka.cmd_config}
    fn = handlers.get(cmd)
    if fn is None:
        print("未知命令: %s\n可用: start / stop / status / deploy / gateway / stop-instance / nightly / sync / config" % cmd)
        sys.exit(2)
    cfg = ka.load_config()
    if cmd in ("deploy", "_run_pipeline", "status", "gateway"):
        res = fn(cfg, extra)
    else:
        res = fn(cfg)
    if isinstance(res, int) and res != 0:
        sys.exit(res)


if __name__ == "__main__":
    main()