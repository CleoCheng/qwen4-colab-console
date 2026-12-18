#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Core business state aggregator, background poller, update manager, and
action dispatcher for the Qwen4 GPU Operations Desktop Console.

Design invariants:
1. All remote I/O (gateway HTTP, Colab CLI / Jupyter REST, GitHub Releases)
   runs in background daemon threads; UI snapshots return in <5ms.
2. Every background action spawns fully detached worker processes (with
   CREATE_NO_WINDOW on Windows) so closing the desktop UI NEVER affects live
   keepalive, provisioning, deployment, or Colab instances.
3. Optional load balancing (`gateway_enabled`): works equally well in
   multi-node VPS gateway mode AND standalone direct mode (no VPS required).
4. Pure Python 3 stdlib — works identically from source checkout and inside a
   PyInstaller-packaged Windows executable.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from app import paths as app_paths
from app.accounts import AccountPoolManager
from app.scheduler import RollingScheduler
from app.updater import UpdateManager
from app.version import APP_VERSION, DEFAULT_UPDATE_REPO

APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = app_paths.bundle_root()
app_paths.ensure_user_data_seeded()

KA_CODE_DIR = PROJECT_ROOT / "Qwen4保活"
if not KA_CODE_DIR.exists():
    KA_CODE_DIR = PROJECT_ROOT / "keepalive"
if str(KA_CODE_DIR) not in sys.path:
    sys.path.insert(0, str(KA_CODE_DIR))

import colab_keepalive as ka  # noqa: E402
import colab_provision as pv  # noqa: E402

KA_DIR = ka.HERE
PROV_DIR = app_paths.provisioner_dir()


def _decode_subprocess_output(raw: bytes) -> str:
    """Decode subprocess bytes cleanly (UTF-8 first, graceful GBK/CP936 fallback on Windows)."""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _open_path_in_os(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_tail_lines(path: Path, max_lines: int = 80, fmt_provision: bool = False) -> list[str]:
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    tail = raw[-max_lines:]
    if fmt_provision:
        return [pv._format_log_line(line) for line in tail]
    return tail


def _read_json_safe(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _is_loopback_url(url: str) -> bool:
    low = str(url or "").lower()
    return "://127.0.0.1" in low or "://localhost" in low or "://[::1]" in low


def _http_get_json_direct(
    url: str,
    api_key: str = "",
    timeout: float = 10.0,
    *,
    allow_proxy_fallback: bool = True,
    prefer_proxy: bool = False,
) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _do(proxies: dict[str, str], to: float) -> tuple[int, Any]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
        try:
            with opener.open(req, timeout=to) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(body)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="ignore")[:300]
        except Exception as exc:
            return 0, f"{type(exc).__name__}: {exc}"

    sys_proxies = {} if _is_loopback_url(url) else (urllib.request.getproxies() or {})
    if prefer_proxy and sys_proxies and allow_proxy_fallback:
        st, data = _do(sys_proxies, min(timeout, 8.0))
        if st != 0:
            return st, data
        return _do({}, timeout)

    st, data = _do({}, min(timeout, 4.5) if (allow_proxy_fallback and sys_proxies) else timeout)
    if st == 0 and allow_proxy_fallback and sys_proxies:
        st2, data2 = _do(sys_proxies, min(timeout, 8.0))
        if st2 != 0:
            return st2, data2
    return st, data


def _http_post_json_direct(
    url: str,
    payload: dict[str, Any],
    api_key: str = "",
    timeout: float = 8.0,
    *,
    allow_proxy_fallback: bool = True,
) -> tuple[int, Any]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _do(proxies: dict[str, str], to: float) -> tuple[int, Any]:
        req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
        try:
            with opener.open(req, timeout=to) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="ignore")[:300]
        except Exception as exc:
            return 0, f"{type(exc).__name__}: {exc}"

    st, data = _do({}, timeout)
    if st == 0 and allow_proxy_fallback and not _is_loopback_url(url):
        sys_proxies = urllib.request.getproxies() or {}
        if sys_proxies:
            st2, data2 = _do(sys_proxies, min(timeout, 8.0))
            if st2 != 0:
                return st2, data2
    return st, data


def _parse_vram_used_from_text(vram_text: str) -> Optional[float]:
    lines = str(vram_text or "").splitlines()
    for ln in lines[1:]:
        parts = [x.strip() for x in ln.split(",")]
        if len(parts) >= 2 and "MiB" in parts[1]:
            try:
                return round(float(parts[1].split()[0]) / 1024.0, 1)
            except ValueError:
                pass
    return None


def _build_standalone_node(
    cfg: dict[str, Any],
    deploy_res: Optional[dict[str, Any]],
    deploy_path: Path,
    sessions: list[dict[str, str]],
    account_info: Optional[dict[str, Any]] = None,
    *,
    node_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Synthesize a rich node object for Standalone Mode (gateway_enabled=False)."""
    if not deploy_res and not sessions:
        return None

    dep = deploy_res or {}
    hw_raw = dep.get("hardware") if isinstance(dep.get("hardware"), dict) else {}
    s0 = sessions[0] if sessions else {}
    cf_url = str(dep.get("cloudflare_url") or dep.get("public_url") or "").strip().rstrip("/")
    openai_url = str(dep.get("openai_base_url") or (f"{cf_url}/v1" if cf_url else "")).strip()
    anth_url = str(dep.get("anthropic_base_url") or cf_url).strip()
    api_key = str(dep.get("api_key") or cfg.get("api_key") or "").strip()
    model_name = str(dep.get("model_alias") or cfg.get("model") or "Qwen4-35B-A3B-Uncensored").strip()

    started_at = dep.get("started_at")
    if not started_at and deploy_path.exists():
        try:
            started_at = round(deploy_path.stat().st_mtime, 1)
        except OSError:
            started_at = None
    now = time.time()
    uptime_s = round(max(0.0, now - float(started_at)), 1) if started_at else 0.0

    vram_used = hw_raw.get("vram_used_gib")
    if vram_used is None:
        vram_used = _parse_vram_used_from_text(str(dep.get("vram_after_load") or ""))

    hw = {
        "gpu_name": hw_raw.get("gpu_name") or (f"Colab {s0['hardware']}" if s0.get("hardware") else ""),
        "instance_type": hw_raw.get("instance_type") or (f"Colab {s0['hardware']}" if s0.get("hardware") else "Colab GPU"),
        "vram_total_gib": hw_raw.get("vram_total_gib") or hw_raw.get("vram_gib"),
        "vram_used_gib": vram_used,
        "gpu_util_pct": hw_raw.get("gpu_util_pct"),
        "cpu_model": hw_raw.get("cpu_model") or "",
        "cpu_cores": hw_raw.get("cpu_cores"),
        "ram_total_gib": hw_raw.get("ram_total_gib") or hw_raw.get("sys_ram_gib"),
        "ram_used_gib": hw_raw.get("ram_used_gib"),
        "disk_total_gib": hw_raw.get("disk_total_gib"),
        "disk_free_gib": hw_raw.get("disk_free_gib"),
        "hostname": hw_raw.get("hostname") or "",
        "endpoint": hw_raw.get("endpoint") or s0.get("endpoint") or "",
        "driver_version": hw_raw.get("driver_version") or "",
    }
    acct = account_info if isinstance(account_info, dict) else {}
    owner_account = str(dep.get("account") or acct.get("email") or cfg.get("colab_account") or "").strip()
    balance_cu = acct.get("balance_cu")
    engine_name = str(dep.get("engine") or "").strip().lower()
    rt = {
        "engine": dep.get("engine") or "",
        "drafter": dep.get("drafter") or "",
        "basalt_pack": dep.get("basalt_pack") or "",
        "quant": dep.get("quant") or "",
        "ctx_size": dep.get("ctx_size") or 0,
        "ctx_per_slot": dep.get("ctx_per_slot") or 0,
        "kv_type": dep.get("kv_type") or "",
        "parallel": dep.get("parallel") or 0,
        "mtp_enabled": dep.get("mtp_enabled"),
        "vision_enabled": dep.get("vision_enabled"),
        "cloudflare_url": cf_url,
        "label": dep.get("node_label") or s0.get("name") or cfg.get("session") or "standalone-node",
        "session": s0.get("name") or cfg.get("session") or "",
        "account": owner_account,
        "balance_cu": balance_cu,
        "consumption_rate_hourly": acct.get("consumption_rate_hourly"),
        "balance_updated_at": acct.get("fetched_at"),
    }
    healthy = bool(sessions) and bool(cf_url or deploy_res)
    slots_total = int(dep.get("parallel") or 0)
    eff_node_id = node_id or f"standalone:{s0.get('name') or cfg.get('session') or 'local'}"
    backend_kind = "basalt" if engine_name == "basalt" else ("llama-server" if deploy_res else "colab-vm")
    return {
        "id": eff_node_id,
        "source": "standalone",
        "healthy": healthy,
        "backend_kind": backend_kind,
        "models": [model_name] if deploy_res else [],
        "inflight": 0,
        "slots_busy": 0,
        "slots_total": slots_total,
        "capacity": max(1, slots_total),
        "load_ratio": 0.0,
        "latency_ms": 0.0,
        "total_requests": 0,
        "total_errors": 0,
        "started_at": started_at,
        "uptime_s": uptime_s,
        "uptime_source": "started_at" if started_at else "unknown",
        "hardware": hw,
        "runtime": rt,
        "access": {
            "openai_base_url": openai_url,
            "anthropic_base_url": anth_url,
            "direct_openai_url": openai_url,
            "direct_anthropic_url": anth_url,
            "api_key": api_key,
            "model": model_name,
            "account": owner_account,
        },
        "last_error": "" if healthy else ("实例在线但尚未部署模型" if sessions else "当前无活跃实例"),
    }


class OpsController:
    """Thread-safe controller owning cached live snapshots, updater, and safe business actions."""

    def __init__(
        self,
        *,
        start_pollers: bool = True,
        on_request_exit: Optional[Callable[[], None]] = None,
        accounts_root: Optional[Path] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._remote_wakeup = threading.Event()
        self._action_lock = threading.Lock()
        self._action_history: list[dict[str, Any]] = []
        self.updater = UpdateManager(
            on_request_exit=on_request_exit,
            on_prepare_upgrade=self._prepare_for_inplace_upgrade,
        )
        self.accounts = AccountPoolManager(
            ka_mod=ka,
            pv_mod=pv,
            accounts_root=accounts_root,
            build_worker_cmd=lambda w, s, a, d: self._build_worker_cmd(w, s, a, detached=d),
            decode_output=_decode_subprocess_output,
        )
        sched_root = Path(accounts_root).parent if accounts_root else app_paths.data_root()
        self.scheduler = RollingScheduler(
            data_root=sched_root,
            action_runner=lambda aid, act: self.accounts.run_account_action(aid, act),
        )

        self._gateway_cache: dict[str, Any] = {
            "ok": False,
            "gateway_enabled": True,
            "mode": "gateway",
            "url": "",
            "openai_base_url": "",
            "anthropic_base_url": "",
            "status": "loading",
            "uptime_s": 0,
            "discovery_mode": "",
            "healthy_nodes": 0,
            "total_discovered_nodes": 0,
            "models": {},
            "routing_stats": {},
            "nodes": [],
            "slots_by_node": {},
            "error": "",
            "updated_at": "",
        }
        self._colab_cache: dict[str, Any] = {
            "sessions": [],
            "kernel_state": "LOADING",
            "kernel_detail": "正在查询远端 Colab 状态...",
            "conns": None,
            "session_name": "",
            "account": {},
            "updated_at": "",
            "error": "",
        }
        self._force_account_refresh = False
        self._last_pushed_balance_keys: dict[str, tuple[Any, Any]] = {}
        self._pending_oauth: dict[str, Any] = {}
        self._gw_fail_streak: int = 0
        self._gw_last_slots_ts: float = 0.0
        self._gw_slots_cache: dict[str, list[dict[str, Any]]] = {}
        self._gw_prefer_proxy_until: float = 0.0
        self._watchdog_cache: dict[str, Any] = {
            "installed": False,
            "summary": "检测中...",
            "ts": 0.0,
        }
        self._deploy_proc_pid: Optional[int] = None
        self._data_root = sched_root
        self._gw_cache_file = sched_root / "gateway_snapshot_cache.json"
        self._gw_ready: bool = False
        self._gw_polling: bool = False
        self._gw_last_done_ts: float = 0.0
        self._colab_ready: bool = False
        self._colab_polling: bool = False
        self._colab_last_done_ts: float = 0.0
        self._pollers_started: bool = bool(start_pollers)
        self._load_disk_gateway_cache()

        self._threads: list[threading.Thread] = []
        if start_pollers:
            self.start_pollers()

    def _load_disk_gateway_cache(self) -> None:
        """Warm-load last persisted gateway snapshot on restart while keeping `_gw_ready=False`
        until the first live gateway poll completes."""
        try:
            raw = _read_json_safe(self._gw_cache_file)
            if not isinstance(raw, dict):
                return
            cached_at = float(raw.get("cached_at") or 0.0)
            if cached_at > 0 and (time.time() - cached_at) > 86400.0:
                return
            snap = raw.get("gateway")
            if isinstance(snap, dict) and snap.get("mode"):
                snap_copy = dict(snap)
                snap_copy["from_cache"] = True
                self._gateway_cache = snap_copy
        except Exception:
            pass

    def _save_disk_gateway_cache(self, snap: dict[str, Any]) -> None:
        try:
            self._gw_cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._gw_cache_file.with_suffix(".json.tmp")
            payload = {"cached_at": round(time.time(), 1), "gateway": snap}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._gw_cache_file)
        except OSError:
            pass

    def start_pollers(self) -> None:
        if self._threads:
            return
        self._pollers_started = True
        t_gw = threading.Thread(target=self._gateway_poll_loop, name="ops-gw-poll", daemon=True)
        t_cb = threading.Thread(target=self._colab_poll_loop, name="ops-colab-poll", daemon=True)
        self._threads = [t_gw, t_cb]
        t_gw.start()
        t_cb.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._remote_wakeup.set()

    def trigger_remote_refresh(self) -> None:
        self._remote_wakeup.set()

    def _record_event(self, action: str, ok: bool, message: str) -> dict[str, Any]:
        entry = {
            "time": _now_iso(),
            "action": action,
            "ok": ok,
            "message": message,
        }
        with self._lock:
            self._action_history.append(entry)
            self._action_history = self._action_history[-30:]
        return entry

    # ---------- Background Pollers ----------

    def _poll_gateway_once(self) -> None:
        self._gw_polling = True
        try:
            self._poll_gateway_once_inner()
        finally:
            self._gw_polling = False
            self._gw_ready = True
            self._gw_last_done_ts = time.time()

    def _poll_gateway_once_inner(self) -> None:
        cfg = ka.load_config()
        gw_enabled = bool(cfg.get("gateway_enabled", True))
        if not gw_enabled:
            snap = {
                "ok": True,
                "gateway_enabled": False,
                "mode": "standalone",
                "url": "",
                "openai_base_url": "",
                "anthropic_base_url": "",
                "status": "standalone",
                "uptime_s": 0,
                "discovery_mode": "standalone",
                "healthy_nodes": 0,
                "total_discovered_nodes": 0,
                "models": {},
                "routing_stats": {},
                "nodes": [],
                "slots_by_node": {},
                "error": "",
                "updated_at": _now_iso(),
            }
            with self._lock:
                self._gateway_cache = snap
            return

        gw_url = pv._sg_fixed_url(cfg)
        if not gw_url:
            snap = {
                "ok": False,
                "gateway_enabled": True,
                "mode": "gateway",
                "url": "",
                "openai_base_url": "",
                "anthropic_base_url": "",
                "status": "unconfigured",
                "uptime_s": 0,
                "discovery_mode": "",
                "healthy_nodes": 0,
                "total_discovered_nodes": 0,
                "models": {},
                "routing_stats": {},
                "nodes": [],
                "slots_by_node": {},
                "error": "尚未配置网关地址 sg_fixed_url（可在配置页填写，或关闭负载均衡切换为单机直连模式）",
                "updated_at": _now_iso(),
            }
            with self._lock:
                self._gateway_cache = snap
            return

        api_key = str(cfg.get("api_key") or "")
        now_m = time.monotonic()
        prefer_proxy = now_m < self._gw_prefer_proxy_until
        t0 = time.monotonic()
        st, data = _http_get_json_direct(
            f"{gw_url}/_gateway/status",
            api_key=api_key,
            timeout=10.0,
            allow_proxy_fallback=True,
            prefer_proxy=prefer_proxy,
        )
        elapsed_s = time.monotonic() - t0
        # If direct route was slow/flaky (>2.5s) and system proxy exists, prefer proxy for 180s
        if st == 200 and not prefer_proxy and elapsed_s > 2.5 and not _is_loopback_url(gw_url):
            if urllib.request.getproxies():
                self._gw_prefer_proxy_until = time.monotonic() + 180.0

        if st == 200 and isinstance(data, dict):
            self._gw_fail_streak = 0
            healthy_cnt = int(data.get("healthy_nodes") or 0)
            slots_by_node = copy.deepcopy(self._gw_slots_cache) if healthy_cnt > 0 else {}
            base_snap = {
                "ok": True,
                "gateway_enabled": True,
                "mode": "gateway",
                "url": gw_url,
                "openai_base_url": f"{gw_url}/v1",
                "anthropic_base_url": gw_url,
                "status": data.get("status", "ok"),
                "uptime_s": data.get("uptime_s", 0),
                "discovery_mode": data.get("discovery_mode", ""),
                "healthy_nodes": healthy_cnt,
                "total_discovered_nodes": int(data.get("total_discovered_nodes") or 0),
                "models": data.get("models") or {},
                "routing_stats": data.get("routing_stats") or {},
                "nodes": data.get("nodes") or [],
                "slots_by_node": slots_by_node,
                "error": "",
                "degraded_warning": "",
                "updated_at": _now_iso(),
            }
            # Publish primary gateway health immediately after 1 RTT so UI unlocks right away
            with self._lock:
                self._gateway_cache = base_snap
                self._gw_ready = True
                self._gw_last_done_ts = time.time()

            # Throttle /slots detail fetches to once every 15s (skip completely when 0 healthy nodes)
            if healthy_cnt > 0 and ((time.monotonic() - self._gw_last_slots_ts) >= 15.0 or not self._gw_slots_cache):
                st_s, sdata = _http_get_json_direct(
                    f"{gw_url}/slots",
                    api_key=api_key,
                    timeout=6.0,
                    allow_proxy_fallback=True,
                    prefer_proxy=(time.monotonic() < self._gw_prefer_proxy_until),
                )
                if st_s == 200 and isinstance(sdata, list):
                    fresh_slots: dict[str, list[dict[str, Any]]] = {}
                    for item in sdata:
                        if isinstance(item, dict):
                            nid = str(item.get("node") or item.get("node_id") or "")
                            slist = item.get("slots") or []
                            if nid and isinstance(slist, list):
                                fresh_slots[nid] = [
                                    {
                                        "id": s.get("id"),
                                        "busy": bool(s.get("is_processing")),
                                        "n_ctx": s.get("n_ctx", 0),
                                        "id_task": s.get("id_task"),
                                    }
                                    for s in slist
                                    if isinstance(s, dict)
                                ]
                    self._gw_slots_cache = fresh_slots
                    self._gw_last_slots_ts = time.monotonic()
                    updated_snap = dict(base_snap, slots_by_node=fresh_slots)
                    with self._lock:
                        self._gateway_cache = updated_snap
                    self._save_disk_gateway_cache(updated_snap)
                    return
            self._save_disk_gateway_cache(base_snap)
        else:
            self._gw_fail_streak += 1
            if not _is_loopback_url(gw_url) and urllib.request.getproxies():
                self._gw_prefer_proxy_until = time.monotonic() + 60.0
            with self._lock:
                prev = copy.deepcopy(self._gateway_cache)
            # Debounce transient network jitter: keep last healthy snapshot for first 2 failures
            if self._gw_fail_streak < 3 and prev.get("ok") and prev.get("url") == gw_url:
                prev["degraded_warning"] = f"网络波动重试中 ({self._gw_fail_streak}/2)"
                with self._lock:
                    self._gateway_cache = prev
                return
            snap = {
                "ok": False,
                "gateway_enabled": True,
                "mode": "gateway",
                "url": gw_url,
                "openai_base_url": f"{gw_url}/v1",
                "anthropic_base_url": gw_url,
                "status": "unreachable",
                "uptime_s": 0,
                "discovery_mode": "",
                "healthy_nodes": 0,
                "total_discovered_nodes": 0,
                "models": {},
                "routing_stats": {},
                "nodes": [],
                "slots_by_node": {},
                "error": f"HTTP {st}: {str(data)[:160]}",
                "degraded_warning": "",
                "updated_at": _now_iso(),
            }
            with self._lock:
                self._gateway_cache = snap

    def _push_local_account_balance(
        self,
        cfg: dict[str, Any],
        acct_info: dict[str, Any],
        *,
        force: bool = False,
    ) -> bool:
        """Push local Colab account's live CU balance to the gateway (account-scoped)."""
        if not bool(cfg.get("gateway_enabled", True)):
            return False
        if acct_info.get("balance_stale") or acct_info.get("auth_status") == "unauthorized":
            return False
        email = str(acct_info.get("email") or "").strip()
        bal = acct_info.get("balance_cu")
        if not email or bal is None:
            return False
        gw_url = pv._sg_fixed_url(cfg)
        if not gw_url:
            return False
        fetched_at = acct_info.get("fetched_at") or round(time.time(), 1)
        email_low = email.lower()
        push_key = (bal, fetched_at)
        with self._lock:
            if not force and self._last_pushed_balance_keys.get(email_low) == push_key:
                return False
        rt_payload: dict[str, Any] = {
            "account": email,
            "balance_cu": bal,
            "balance_updated_at": fetched_at,
        }
        if acct_info.get("consumption_rate_hourly") is not None:
            rt_payload["consumption_rate_hourly"] = acct_info["consumption_rate_hourly"]
        st, _ = _http_post_json_direct(
            f"{gw_url}/_gateway/node_meta",
            {"account": email, "runtime": rt_payload},
            api_key=str(cfg.get("api_key") or ""),
            timeout=5.0,
        )
        if st == 200:
            with self._lock:
                self._last_pushed_balance_keys[email_low] = push_key
            return True
        return False

    def _poll_colab_once(self) -> None:
        self._colab_polling = True
        try:
            self._poll_colab_once_inner()
        finally:
            self._colab_polling = False
            self._colab_ready = True
            self._colab_last_done_ts = time.time()

    def _poll_colab_once_inner(self) -> None:
        cfg = ka.load_config()
        force_acct = self._force_account_refresh
        self._force_account_refresh = False

        # Ensure keyring auto-migration runs once before deciding multi-account vs legacy single-account mode
        self.accounts.ensure_migrated_from_keyring()
        profiles = self.accounts.list_profiles()

        sessions_list: list[dict[str, str]] = []
        sess_err = ""
        k_state = "NONE"
        k_detail = "当前账号无活跃 Colab 实例"
        conns = None
        acct_info: dict[str, Any] = {}

        if profiles:
            # Multi-account pool active: skip the 6-8s legacy global keyring poll completely and
            # poll all bound accounts in parallel immediately at t=0!
            try:
                multi_snaps = self.accounts.poll_all_once(force_account_refresh=force_acct)
                for _aid, msnap in multi_snaps.items():
                    ma = msnap.get("account") if isinstance(msnap, dict) else None
                    if isinstance(ma, dict) and ma.get("email") and ma.get("balance_cu") is not None:
                        self._push_local_account_balance(cfg, ma, force=force_acct)

                # Mirror first active (or first) bound account into legacy _colab_cache for compatibility
                picked_snap = next(
                    (ms for ms in multi_snaps.values() if isinstance(ms, dict) and (ms.get("sessions") or [])),
                    next((ms for ms in multi_snaps.values() if isinstance(ms, dict)), None),
                )
                if isinstance(picked_snap, dict):
                    sessions_list = list(picked_snap.get("sessions") or [])
                    k_state = str(picked_snap.get("kernel_state") or "NONE")
                    k_detail = str(picked_snap.get("kernel_detail") or "")
                    conns = picked_snap.get("conns")
                    acct_info = dict(picked_snap.get("account") or {})
                    sess_err = str(picked_snap.get("error") or "")

                # Run rolling provisioning / pre-warm / auto-keepalive / drop-recovery / anomaly-healing scheduler tick
                with self._lock:
                    gw_nodes_copy = copy.deepcopy(self._gateway_cache.get("nodes") or [])
                    gw_reachable = bool(self._gateway_cache.get("ok"))
                gw_en = bool(cfg.get("gateway_enabled", True))
                accts_snap = self.accounts.get_accounts_snapshot(gateway_enabled=gw_en, gateway_nodes=gw_nodes_copy)
                tick_actions = self.scheduler.tick(
                    accts_snap,
                    gw_nodes_copy,
                    gateway_enabled=gw_en,
                    gateway_reachable=gw_reachable,
                )
                for ev in tick_actions:
                    if ev.get("action") in ("deploy_now", "keepalive_cleanup", "provision_stop"):
                        self._record_event(f"anomaly_{ev['action']}", bool(ev.get("ok")), str(ev.get("reason") or ""))
            except Exception:
                pass
        else:
            # Legacy single-account mode (no bound multi-account profiles yet)
            sid = ka.stream_pid()
            try:
                active = ka.list_sessions(cfg)
                if active is None:
                    sess_err = "查询 Colab 会话列表失败（请检查代理或 colab 登录状态）"
                else:
                    for name, hw, ep in active:
                        sessions_list.append({"name": name, "hardware": hw, "endpoint": ep})
            except Exception as exc:
                sess_err = f"{type(exc).__name__}: {exc}"

            if sessions_list:
                try:
                    k_state, k_detail = ka.get_status_follow(cfg, force_remote=(sid is None))
                    conns = ka._extract_remote_conns(k_detail)
                except Exception as exc:
                    k_state = "ERR"
                    k_detail = f"{type(exc).__name__}: {exc}"
            elif sess_err:
                k_state = "ERR"
                k_detail = sess_err

            try:
                acct_info = ka.detect_colab_account(cfg, force_refresh=force_acct, ttl_s=60)
                if isinstance(acct_info, dict) and acct_info.get("email") and acct_info.get("balance_cu") is not None:
                    self._push_local_account_balance(cfg, acct_info, force=force_acct)
            except Exception:
                acct_info = {}

        with self._lock:
            self._colab_cache = {
                "sessions": sessions_list,
                "kernel_state": k_state,
                "kernel_detail": k_detail,
                "conns": conns,
                "session_name": cfg.get("session", ""),
                "proxy_desc": cfg.get("proxy_desc", "?"),
                "account": acct_info,
                "updated_at": _now_iso(),
                "error": sess_err,
            }

    def _gateway_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._poll_gateway_once()
            except Exception:
                pass
            self._stop_event.wait(4.0)

    def _colab_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self._remote_wakeup.clear()
            try:
                self._poll_colab_once()
            except Exception:
                pass
            self._remote_wakeup.wait(25.0)

    # ---------- Snapshot & Workflow Derivation ----------

    def _get_watchdog_info(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if (now - self._watchdog_cache.get("ts", 0.0)) < 30.0:
                return {
                    "installed": self._watchdog_cache["installed"],
                    "summary": self._watchdog_cache["summary"],
                }
        installed, summary = ka._watchdog_status()
        with self._lock:
            self._watchdog_cache = {"installed": installed, "summary": summary, "ts": now}
        return {"installed": installed, "summary": summary}

    def _is_manual_deploy_running(self) -> bool:
        with self._lock:
            dpid = self._deploy_proc_pid
        if dpid and ka.pid_running(dpid):
            return True
        with self._lock:
            self._deploy_proc_pid = None
        return False

    def _compute_workflow_stages(
        self,
        *,
        gateway_enabled: bool,
        prov_running: bool,
        pipeline_phase: str,
        manual_deploying: bool,
        has_active_session: bool,
        deploy_result: Optional[dict[str, Any]],
        gw_healthy_nodes: int,
        ka_running: bool,
        ka_manual_stop: bool,
        kernel_state: str,
    ) -> list[dict[str, str]]:
        # Stage 1: Provision GPU
        is_dep_legacy = manual_deploying or pipeline_phase == "deploying"
        if has_active_session:
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "done", "detail": "已获取活跃 Colab GPU 实例"}
        elif is_dep_legacy:
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "done", "detail": "已获取 GPU，正在自动部署"}
        elif prov_running or pipeline_phase == "provisioning":
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "running", "detail": "正在轮询分配空闲 GPU..."}
        elif pipeline_phase == "failed":
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "error", "detail": "上次抢占异常退出"}
        else:
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "idle", "detail": "待命（点击「启动全自动抢占」）"}

        # Stage 2: Deploy model
        if manual_deploying or pipeline_phase == "deploying":
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "running", "detail": "正在部署 llama-server (768K q8_0)..."}
        elif pipeline_phase == "deploy_failed":
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "error", "detail": "部署失败，请查看部署日志"}
        elif has_active_session and (pipeline_phase == "done" or deploy_result):
            q = (deploy_result or {}).get("quant") or "Q8_0"
            ctx = (deploy_result or {}).get("ctx_size") or 0
            par = (deploy_result or {}).get("parallel") or 0
            detail = f"{q} · {ctx // 1024}K · {par}槽" if ctx else "模型服务已部署"
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "done", "detail": detail}
        elif has_active_session:
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "warn", "detail": "实例在线但待部署模型"}
        else:
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "idle", "detail": "抢占成功后自动触发"}

        # Stage 3: Gateway pool OR Standalone Cloudflare tunnel
        if gateway_enabled:
            if gw_healthy_nodes >= 2:
                s3 = {"id": "gateway", "title": "3. 接入网关负载均衡", "state": "done", "detail": f"多节点集群在线 ({gw_healthy_nodes} 台健康)"}
            elif gw_healthy_nodes == 1:
                s3 = {"id": "gateway", "title": "3. 接入网关负载均衡", "state": "done", "detail": "单节点健康服务中 (1 台在线)"}
            else:
                s3 = {"id": "gateway", "title": "3. 接入网关负载均衡", "state": "warn", "detail": "当前网关无健康后端节点"}
        else:
            pub_url = (deploy_result or {}).get("cloudflare_url") or (deploy_result or {}).get("public_url") or ""
            if has_active_session and pub_url:
                s3 = {"id": "gateway", "title": "3. 单机公网直连 (免VPS)", "state": "done", "detail": "Cloudflare 隧道已就绪，节点卡片可复制 API"}
            elif has_active_session:
                s3 = {"id": "gateway", "title": "3. 单机公网直连 (免VPS)", "state": "warn", "detail": "等待部署生成公网 API 地址"}
            else:
                s3 = {"id": "gateway", "title": "3. 单机公网直连 (免VPS)", "state": "idle", "detail": "已关闭 VPS 负载均衡，部署后直出 API"}

        # Stage 4: Keepalive
        if ka_manual_stop:
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "warn", "detail": "已手动停止（守护暂停）"}
        elif ka_running and has_active_session and kernel_state == "BUSY":
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "done", "detail": "内核 BUSY · 自动守护运行中"}
        elif ka_running:
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "running", "detail": "保活巡检待命，等待实例上线"}
        else:
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "idle", "detail": "保活未运行"}

        return [s1, s2, s3, s4]

    def get_snapshot(self) -> dict[str, Any]:
        raw_cfg = _read_json_safe(ka.CONFIG_FILE) or {}
        cfg = ka.load_config()
        gw_enabled = bool(cfg.get("gateway_enabled", True))
        sd = pv.state_dir(cfg)

        ka_pid = ka.get_pid()
        ka_stream_pid = ka.stream_pid()
        ka_stop = ka.STOP_FILE.exists()
        watchdog = self._get_watchdog_info()

        prov_pid = pv.provisioner_pid(cfg)
        wrap_pid = pv.wrapper_pid()
        manual_deploying = self._is_manual_deploy_running()
        pipeline_st = _read_json_safe(sd / "pipeline_status.json") or {}
        prov_st = _read_json_safe(sd / "status.json") or {}
        deploy_path = sd / "deploy_result.json"
        deploy_res = _read_json_safe(deploy_path)
        gpu_cache = _read_json_safe(ka.GPU_CACHE) or {}

        with self._lock:
            gw_snap = copy.deepcopy(self._gateway_cache)
            cb_snap = copy.deepcopy(self._colab_cache)
            history = list(self._action_history)

        api_key = str(cfg.get("api_key") or (deploy_res or {}).get("api_key") or "").strip()
        model_default = str(cfg.get("model") or (deploy_res or {}).get("model_alias") or "Qwen4-35B-A3B-Uncensored")

        # Synthesize standalone node(s) OR attach per-node copyable API access details
        if not gw_enabled:
            gw_snap["gateway_enabled"] = False
            gw_snap["mode"] = "standalone"
            gw_snap["ok"] = True
            gw_snap["status"] = "standalone"

            standalone_nodes: list[dict[str, Any]] = []
            profiles = self.accounts.list_profiles()
            if profiles:
                raw_accts = self.accounts.get_accounts_snapshot(gateway_enabled=False, gateway_nodes=[])
                primary_dep_res: Optional[dict[str, Any]] = None
                for pa in raw_accts:
                    pa_sess = pa.get("sessions") or []
                    if not pa_sess:
                        continue
                    aid = pa["id"]
                    pstate = self.accounts.profile_dir(aid) / "provisioner_state"
                    acct_dep_path = pstate / "deploy_result.json"
                    acct_dep_res = _read_json_safe(acct_dep_path)
                    # Ignore stale deploy_result.json from an older VM if a newer success.json exists
                    if acct_dep_res:
                        succ_p = pstate / "success.json"
                        try:
                            if succ_p.exists() and acct_dep_path.exists() and (
                                succ_p.stat().st_mtime > acct_dep_path.stat().st_mtime + 10.0
                            ):
                                acct_dep_res = None
                        except OSError:
                            pass
                    acct_cfg = self.accounts._build_runtime_cfg(aid)
                    em = str(pa.get("email") or aid).strip()
                    tag = str(pa.get("label") or (em.split("@", 1)[0] if "@" in em else aid)).strip()
                    s_name = str(pa_sess[0].get("name") or acct_cfg.get("session") or "local").strip()
                    nid = f"standalone:{tag}" if len(profiles) > 1 else f"standalone:{s_name}"
                    node = _build_standalone_node(
                        acct_cfg,
                        acct_dep_res,
                        acct_dep_path,
                        pa_sess,
                        account_info=pa.get("account") if isinstance(pa.get("account"), dict) else None,
                        node_id=nid,
                    )
                    if node:
                        standalone_nodes.append(node)
                        if acct_dep_res and (primary_dep_res is None or node["healthy"]):
                            primary_dep_res = acct_dep_res
                standalone_nodes.sort(key=lambda n: (0 if n.get("healthy") else 1, str(n.get("id") or "")))
                if not deploy_res and primary_dep_res:
                    deploy_res = primary_dep_res
            else:
                legacy_node = _build_standalone_node(
                    cfg,
                    deploy_res,
                    deploy_path,
                    cb_snap.get("sessions") or [],
                    account_info=cb_snap.get("account") if isinstance(cb_snap.get("account"), dict) else None,
                )
                if legacy_node:
                    standalone_nodes.append(legacy_node)

            if standalone_nodes:
                primary_node = standalone_nodes[0]
                gw_snap["nodes"] = standalone_nodes
                gw_snap["healthy_nodes"] = sum(1 for n in standalone_nodes if n.get("healthy"))
                gw_snap["total_discovered_nodes"] = len(standalone_nodes)
                acc = primary_node["access"]
                gw_snap["url"] = acc.get("anthropic_base_url") or ""
                gw_snap["openai_base_url"] = acc.get("openai_base_url") or ""
                gw_snap["anthropic_base_url"] = acc.get("anthropic_base_url") or ""
                if not api_key and acc.get("api_key"):
                    api_key = str(acc["api_key"]).strip()
                if acc.get("model") and not str(raw_cfg.get("model") or "").strip():
                    model_default = str(acc["model"]).strip()
                models_map: dict[str, list[str]] = {}
                for sn in standalone_nodes:
                    if not sn.get("healthy"):
                        continue
                    for m_name in sn.get("models") or []:
                        models_map.setdefault(m_name, []).append(sn["id"])
                if models_map:
                    gw_snap["models"] = models_map
            else:
                gw_snap["nodes"] = []
                gw_snap["healthy_nodes"] = 0
                gw_snap["total_discovered_nodes"] = 0
                gw_snap["url"] = ""
                gw_snap["openai_base_url"] = ""
                gw_snap["anthropic_base_url"] = ""
        else:
            gw_snap["gateway_enabled"] = True
            gw_snap["mode"] = "gateway"
            gw_url = gw_snap.get("url") or pv._sg_fixed_url(cfg)
            gw_openai = gw_snap.get("openai_base_url") or (f"{gw_url}/v1" if gw_url else "")
            gw_anth = gw_snap.get("anthropic_base_url") or gw_url
            # Build lookup of freshest locally known CU balances (default keyring + all bound accounts)
            acct_pool_snap = self.accounts.get_accounts_snapshot()
            known_balances: dict[str, dict[str, Any]] = {}
            local_acct = cb_snap.get("account") if isinstance(cb_snap.get("account"), dict) else {}
            if local_acct.get("email") and local_acct.get("balance_cu") is not None:
                known_balances[str(local_acct["email"]).strip().lower()] = local_acct
            for pa in acct_pool_snap:
                ma = pa.get("account") if isinstance(pa.get("account"), dict) else {}
                em = str(ma.get("email") or pa.get("email") or "").strip().lower()
                if em and ma.get("balance_cu") is not None:
                    prev_b = known_balances.get(em)
                    if not prev_b or float(ma.get("fetched_at") or 0.0) >= float(prev_b.get("fetched_at") or 0.0):
                        known_balances[em] = ma

            for n in gw_snap.get("nodes") or []:
                rt = n.get("runtime") if isinstance(n.get("runtime"), dict) else {}
                node_acct = str(rt.get("account") or "").strip()
                kb = known_balances.get(node_acct.lower()) if node_acct else None
                if kb and kb.get("balance_cu") is not None:
                    node_bal_ts = float(rt.get("balance_updated_at") or 0.0)
                    kb_ts = float(kb.get("fetched_at") or 0.0)
                    if rt.get("balance_cu") is None or kb_ts > node_bal_ts:
                        rt["balance_cu"] = kb["balance_cu"]
                        if kb.get("consumption_rate_hourly") is not None:
                            rt["consumption_rate_hourly"] = kb["consumption_rate_hourly"]
                        if kb_ts > 0:
                            rt["balance_updated_at"] = kb_ts
                        n["runtime"] = rt
                cf_url = str(rt.get("cloudflare_url") or "").strip().rstrip("/")
                node_models = n.get("models") or []
                n["access"] = {
                    "openai_base_url": gw_openai,
                    "anthropic_base_url": gw_anth,
                    "direct_openai_url": f"{cf_url}/v1" if cf_url else "",
                    "direct_anthropic_url": cf_url,
                    "api_key": api_key,
                    "model": node_models[0] if node_models else model_default,
                    "account": node_acct,
                }

        # Compute total slots across all healthy nodes
        total_slots = 0
        busy_slots = 0
        total_inflight = 0
        for n in gw_snap.get("nodes") or []:
            if n.get("healthy"):
                total_slots += int(n.get("slots_total") or 0)
                busy_slots += int(n.get("slots_busy") or 0)
                total_inflight += int(n.get("inflight") or 0)

        pipeline_phase = str(pipeline_st.get("phase") or "")
        if prov_pid and not pipeline_phase:
            pipeline_phase = "provisioning"
        if manual_deploying:
            pipeline_phase = "deploying"

        has_active_session = len(cb_snap.get("sessions") or []) > 0
        stages = self._compute_workflow_stages(
            gateway_enabled=gw_enabled,
            prov_running=bool(prov_pid or wrap_pid),
            pipeline_phase=pipeline_phase,
            manual_deploying=manual_deploying,
            has_active_session=has_active_session,
            deploy_result=deploy_res,
            gw_healthy_nodes=int(gw_snap.get("healthy_nodes") or 0),
            ka_running=bool(ka_pid),
            ka_manual_stop=ka_stop,
            kernel_state=str(cb_snap.get("kernel_state") or ""),
        )

        recommended_log = "keepalive"
        if manual_deploying or pipeline_phase == "deploying":
            recommended_log = "deploy"
        elif prov_pid or wrap_pid or pipeline_phase == "provisioning":
            recommended_log = "provisioner"

        if recommended_log == "deploy":
            activity_lines = _read_tail_lines(sd / "deploy.log", 20)
        elif recommended_log == "provisioner":
            lf = sd / ("provisioner.log" if (sd / "provisioner.log").exists() else "provisioner.out.log")
            activity_lines = _read_tail_lines(lf, 20, fmt_provision=True)
        else:
            activity_lines = _read_tail_lines(ka.LOG_FILE, 20)

        accounts_list = self.accounts.get_accounts_snapshot(
            gateway_enabled=gw_enabled,
            gateway_nodes=gw_snap.get("nodes") or [],
        )
        acct_total_cu = 0.0
        acct_has_cu = False
        for pa in accounts_list:
            b = (pa.get("account") or {}).get("balance_cu")
            if b is not None:
                acct_total_cu += float(b)
                acct_has_cu = True
        default_focus_id = ""
        for pred in (
            lambda a: bool((a.get("deploy") or {}).get("deploying")),
            lambda a: bool((a.get("provision") or {}).get("provisioning")),
            lambda a: len(a.get("sessions") or []) > 0,
            lambda a: True,
        ):
            picked = next((a["id"] for a in accounts_list if pred(a)), "")
            if picked:
                default_focus_id = picked
                break
        accounts_summary = {
            "total": len(accounts_list),
            "provisioning": sum(1 for a in accounts_list if (a.get("provision") or {}).get("provisioning")),
            "deploying": sum(1 for a in accounts_list if (a.get("deploy") or {}).get("deploying")),
            "active_sessions": sum(len(a.get("sessions") or []) for a in accounts_list),
            "keepalive_running": sum(1 for a in accounts_list if (a.get("keepalive") or {}).get("running")),
            "gateway_online": sum(1 for a in accounts_list if a.get("gateway_healthy")),
            "auth_error": sum(
                1
                for a in accounts_list
                if (a.get("account") or {}).get("auth_status") == "unauthorized"
                or (a.get("provision") or {}).get("state") == "blocked_auth"
            ),
            "total_balance_cu": round(acct_total_cu, 2) if acct_has_cu else None,
            "default_focus_id": default_focus_id,
        }

        rolling_snap = self.scheduler.get_snapshot(
            accounts_list,
            gateway_enabled=gw_enabled,
            gateway_reachable=bool(gw_snap.get("ok")),
        )
        per_acct_roll = rolling_snap.get("per_account") or {}
        for pa in accounts_list:
            pa["rolling"] = per_acct_roll.get(pa["id"]) or {}
        anomalies_list = list(rolling_snap.get("anomalies") or [])

        now_ts = time.time()
        acct_sync = self.accounts.get_sync_state(profiles=[{"id": a["id"]} for a in accounts_list])
        gw_ready = bool(self._gw_ready or not gw_enabled)
        accounts_ready = (len(accounts_list) == 0) or bool(acct_sync["all_synced"])
        colab_done = accounts_ready if accounts_list else bool(self._colab_ready)
        sync_meta = {
            "pollers_started": bool(self._pollers_started),
            "initial_ready": bool(gw_ready and colab_done),
            "gateway_ready": gw_ready,
            "accounts_ready": accounts_ready,
            "gateway_polling": bool(self._gw_polling),
            "colab_polling": bool(self._colab_polling),
            "syncing_accounts": int(acct_sync["syncing_count"]),
            "gateway_updated_ts": round(self._gw_last_done_ts, 1),
            "colab_updated_ts": round(self._colab_last_done_ts, 1),
            "gateway_age_s": round(max(0.0, now_ts - self._gw_last_done_ts), 1) if self._gw_last_done_ts > 0 else None,
            "colab_age_s": round(max(0.0, now_ts - self._colab_last_done_ts), 1) if self._colab_last_done_ts > 0 else None,
        }

        return {
            "timestamp": _now_iso(),
            "app_version": APP_VERSION,
            "is_frozen": app_paths.is_frozen(),
            "data_dir": str(app_paths.data_root()),
            "update_repo": str(raw_cfg.get("update_repo") or DEFAULT_UPDATE_REPO),
            "update_status": self.updater.get_status(),
            "mode": "gateway" if gw_enabled else "standalone",
            "gateway_enabled": gw_enabled,
            "sync": sync_meta,
            "accounts": accounts_list,
            "accounts_summary": accounts_summary,
            "rolling": rolling_snap,
            "anomalies": anomalies_list,
            "workflow": {
                "stages": stages,
                "phase": pipeline_phase or ("running" if has_active_session else "idle"),
                "recommended_log": recommended_log,
                "activity_lines": activity_lines,
            },
            "gateway": {
                **gw_snap,
                "api_key": api_key,
                "model": model_default,
                "total_slots": total_slots,
                "busy_slots": busy_slots,
                "free_slots": max(0, total_slots - busy_slots),
                "total_inflight": total_inflight,
            },
            "colab": {
                **cb_snap,
                "gpu_supported": gpu_cache.get("supported") or [],
                "gpu_resolved": gpu_cache.get("resolved") or {},
            },
            "keepalive": {
                "running": bool(ka_pid),
                "pid": ka_pid,
                "stream_running": bool(ka_stream_pid),
                "stream_pid": ka_stream_pid,
                "manual_stopped": ka_stop,
                "watchdog": watchdog,
                "interval": f"{cfg['min_interval']}-{cfg['max_interval']}s",
                "idle_restart_rounds": cfg.get("idle_restart_rounds", 3),
                "proxy_desc": cfg.get("proxy_desc", "?"),
            },
            "provision": {
                "running": bool(prov_pid or wrap_pid),
                "provisioner_pid": prov_pid,
                "wrapper_pid": wrap_pid,
                "manual_deploying": manual_deploying,
                "pipeline": pipeline_st,
                "status": {
                    "state": prov_st.get("state", ""),
                    "attempt": prov_st.get("attempt", 0),
                    "last_event": pv._format_log_line(str(prov_st.get("last_event") or "")),
                    "gpu_schedule": prov_st.get("gpu_schedule") or prov_st.get("target_gpus") or [],
                    "updated_at": prov_st.get("updated_at", ""),
                },
                "deploy_result": {
                    "engine": (deploy_res or {}).get("engine"),
                    "drafter": (deploy_res or {}).get("drafter"),
                    "quant": (deploy_res or {}).get("quant"),
                    "ctx_size": (deploy_res or {}).get("ctx_size"),
                    "ctx_per_slot": (deploy_res or {}).get("ctx_per_slot"),
                    "parallel": (deploy_res or {}).get("parallel"),
                    "kv_type": (deploy_res or {}).get("kv_type"),
                    "vision_enabled": (deploy_res or {}).get("vision_enabled"),
                    "mtp_enabled": (deploy_res or {}).get("mtp_enabled"),
                    "model_alias": (deploy_res or {}).get("model_alias"),
                    "cloudflare_url": (deploy_res or {}).get("cloudflare_url"),
                } if deploy_res else None,
            },
            "recent_events": history[-12:],
        }

    def get_logs(self, source: str, lines: int = 120, account_id: str = "") -> dict[str, Any]:
        if str(account_id or "").strip():
            return self.accounts.get_account_logs(str(account_id).strip(), source, lines)
        cfg = ka.load_config()
        sd = pv.state_dir(cfg)
        lines = max(10, min(500, int(lines)))
        mapping: dict[str, tuple[Path, bool, str]] = {
            "provisioner": (
                sd / ("provisioner.log" if (sd / "provisioner.log").exists() else "provisioner.out.log"),
                True,
                "抢占引擎日志 (provisioner.log)",
            ),
            "pipeline": (pv.WRAPPER_LOG, False, "流水线调度日志 (colab_provision.log)"),
            "deploy": (sd / "deploy.log", False, "模型无头部署日志 (deploy.log)"),
            "keepalive": (ka.LOG_FILE, False, "保活心跳日志 (colab_keepalive.log)"),
            "stream": (ka.STREAM_LOG, False, "保活流错误日志 (colab_stream.log)"),
        }
        path, fmt_p, label = mapping.get(source, mapping["keepalive"])
        content = _read_tail_lines(path, lines, fmt_provision=fmt_p)
        mtime = ""
        if path.exists():
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            except OSError:
                pass
        return {
            "source": source,
            "label": label,
            "path": str(path),
            "exists": path.exists(),
            "updated_at": mtime,
            "lines": content,
        }

    # ---------- Config Management ----------

    def get_config(self) -> dict[str, Any]:
        raw = _read_json_safe(ka.CONFIG_FILE) or {}
        eff = ka.load_config()
        prov = raw.get("provision") if isinstance(raw.get("provision"), dict) else {}
        dep = raw.get("deploy") if isinstance(raw.get("deploy"), dict) else {}
        gpu_rounds = prov.get("gpu_rounds") if isinstance(prov.get("gpu_rounds"), dict) else {}
        return {
            "session": str(raw.get("session") or ""),
            "colab_exe": str(raw.get("colab_exe") or ""),
            "colab_account": str(raw.get("colab_account") or ""),
            "node_label": str(raw.get("node_label") or ""),
            "colab_auth": str(raw.get("colab_auth") or "oauth2"),
            "colab_proxy": str(raw.get("colab_proxy", "auto")),
            "vps_proxy_url": str(raw.get("vps_proxy_url") or ""),
            "gateway_enabled": bool(eff.get("gateway_enabled", False)),
            "sg_fixed_url": str(raw.get("sg_fixed_url") or ""),
            "sg_openai_base_url": str(raw.get("sg_openai_base_url") or ""),
            "sg_tunnel_host": str(raw.get("sg_tunnel_host") or ""),
            "sg_tunnel_user": str(raw.get("sg_tunnel_user") or "colabtun"),
            "sg_tunnel_port": int(raw.get("sg_tunnel_port") or 18080),
            "sg_tunnel_port_pool": str(raw.get("sg_tunnel_port_pool") or "18100-18199"),
            "api_key": str(raw.get("api_key") or ""),
            "model": str(raw.get("model") or "Qwen4-35B-A3B-Uncensored"),
            "min_interval": int(raw.get("min_interval") or 300),
            "max_interval": int(raw.get("max_interval") or 480),
            "idle_restart_rounds": int(raw.get("idle_restart_rounds", 3)),
            "update_repo": str(raw.get("update_repo") or DEFAULT_UPDATE_REPO),
            "github_token": str(raw.get("github_token") or ""),
            "provision": {
                "gpus": str(prov.get("gpus") or "G4,H100"),
                "g4_rounds": int(gpu_rounds.get("G4", 1)),
                "h100_rounds": int(gpu_rounds.get("H100", 0)),
                "min_timeout": int(prov.get("min_timeout") or 120),
                "max_timeout": int(prov.get("max_timeout") or 180),
                "auto_deploy": bool(prov.get("auto_deploy", True)),
                "auto_keepalive": bool(prov.get("auto_keepalive", True)),
                "sync_ccswitch": bool(prov.get("sync_ccswitch", True)),
            },
            "deploy": {
                "engine": str(dep.get("engine") or "auto"),
                "basalt_pack": str(dep.get("basalt_pack") or "nvfp4_openuncensored"),
                "basalt_drafter": str(dep.get("basalt_drafter") or "auto"),
                "kv_type": str(dep.get("kv_type") or "q8_0"),
                "ctx_size": int(dep.get("ctx_size") or 0),
                "ctx_per_slot": int(dep.get("ctx_per_slot") or 262144),
                "parallel": int(dep.get("parallel") or 3),
                "safe_kv_pool": bool(dep.get("safe_kv_pool", True)),
                "codex_auto_compact_limit": int(dep.get("codex_auto_compact_limit") or 131072),
            },
            "config_path": str(ka.CONFIG_FILE),
            "data_dir": str(app_paths.data_root()),
            "keys_dir": str(Path(eff["provisioner_dir"]) / "keys"),
        }

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Invalid configuration payload")
        raw = _read_json_safe(ka.CONFIG_FILE) or {}

        if "gateway_enabled" in payload:
            raw["gateway_enabled"] = bool(payload["gateway_enabled"])

        for str_key in (
            "session", "colab_exe", "colab_account", "node_label", "colab_auth", "colab_proxy", "vps_proxy_url",
            "sg_fixed_url", "sg_openai_base_url", "sg_tunnel_host",
            "sg_tunnel_user", "sg_tunnel_port_pool", "api_key", "model",
            "update_repo", "github_token",
        ):
            if str_key in payload and payload[str_key] is not None:
                raw[str_key] = str(payload[str_key]).strip()

        if "colab_exe" in payload and payload["colab_exe"] is not None:
            cleaned_exe = str(payload["colab_exe"]).strip()
            while len(cleaned_exe) >= 2 and cleaned_exe[0] == cleaned_exe[-1] and cleaned_exe[0] in ('"', "'"):
                cleaned_exe = cleaned_exe[1:-1].strip()
            if not cleaned_exe:
                raw["colab_exe"] = ""
            else:
                norm_exe = (
                    ka.normalize_colab_exe_path(cleaned_exe)
                    if hasattr(ka, "normalize_colab_exe_path")
                    else cleaned_exe
                )
                if norm_exe:
                    raw["colab_exe"] = norm_exe
                else:
                    p_chk = Path(cleaned_exe).expanduser()
                    if p_chk.is_dir():
                        raise ValueError(
                            "Colab CLI 路径不能填文件夹（未在该目录下找到 colab.exe），"
                            "请填写具体的 colab.exe 完整路径，或留空自动探测"
                        )
                    raise ValueError(
                        f"Colab CLI 路径不存在或无法执行: {cleaned_exe}"
                        "（请填写具体的 colab.exe 完整路径，或留空自动探测）"
                    )

        if raw.get("sg_fixed_url") and not raw.get("sg_openai_base_url"):
            raw["sg_openai_base_url"] = raw["sg_fixed_url"].rstrip("/") + "/v1"

        for int_key, lo, hi in (
            ("sg_tunnel_port", 1, 65535),
            ("min_interval", 60, 3600),
            ("max_interval", 60, 3600),
            ("idle_restart_rounds", 0, 20),
        ):
            if int_key in payload and payload[int_key] is not None:
                val = int(payload[int_key])
                if not (lo <= val <= hi):
                    raise ValueError(f"{int_key} 超出允许范围 [{lo}, {hi}]")
                raw[int_key] = val

        if int(raw.get("max_interval", 480)) < int(raw.get("min_interval", 300)):
            raw["min_interval"], raw["max_interval"] = raw["max_interval"], raw["min_interval"]

        if isinstance(payload.get("provision"), dict):
            p_in = payload["provision"]
            p_cur = raw.get("provision") if isinstance(raw.get("provision"), dict) else {}
            if "gpus" in p_in:
                p_cur["gpus"] = str(p_in["gpus"]).strip() or "G4"
            rounds = p_cur.get("gpu_rounds") if isinstance(p_cur.get("gpu_rounds"), dict) else {}
            if "g4_rounds" in p_in:
                rounds["G4"] = max(0, int(p_in["g4_rounds"]))
            if "h100_rounds" in p_in:
                rounds["H100"] = max(0, int(p_in["h100_rounds"]))
            p_cur["gpu_rounds"] = rounds
            for k in ("min_timeout", "max_timeout"):
                if k in p_in:
                    p_cur[k] = max(30, min(600, int(p_in[k])))
            for k in ("auto_deploy", "auto_keepalive", "sync_ccswitch"):
                if k in p_in:
                    p_cur[k] = bool(p_in[k])
            raw["provision"] = p_cur

        if isinstance(payload.get("deploy"), dict):
            d_in = payload["deploy"]
            d_cur = raw.get("deploy") if isinstance(raw.get("deploy"), dict) else {}
            if "engine" in d_in:
                eng = str(d_in["engine"]).strip().lower()
                if eng not in ("auto", "basalt", "llama"):
                    raise ValueError("deploy.engine 仅支持 auto / basalt / llama")
                d_cur["engine"] = eng
            if "basalt_pack" in d_in:
                bp = str(d_in["basalt_pack"]).strip().lower()
                if bp not in ("nvfp4_openuncensored", "nvfp4_abliterated", "mxfp8_abliterated", "nvfp4_official"):
                    raise ValueError("deploy.basalt_pack 仅支持 nvfp4_openuncensored / nvfp4_abliterated / mxfp8_abliterated / nvfp4_official")
                d_cur["basalt_pack"] = bp
            if "basalt_drafter" in d_in:
                bd = str(d_in["basalt_drafter"]).strip().lower()
                if bd not in ("auto", "dflash2", "dmtp", "mtp", "off"):
                    raise ValueError("deploy.basalt_drafter 仅支持 auto / dflash2 / dmtp / mtp / off")
                d_cur["basalt_drafter"] = bd
            if "kv_type" in d_in:
                kv = str(d_in["kv_type"]).strip()
                if kv not in ("auto", "q8_0", "nvfp4", "f16", "bf16"):
                    raise ValueError("kv_type 仅支持 auto / q8_0 / nvfp4 / f16 / bf16")
                d_cur["kv_type"] = kv
            for k, lo, hi in (
                ("ctx_size", 0, 2097152),
                ("ctx_per_slot", 0, 1048576),
                ("parallel", 1, 16),
                ("codex_auto_compact_limit", 16384, 524288),
            ):
                if k in d_in:
                    val = int(d_in[k])
                    if not (lo <= val <= hi):
                        raise ValueError(f"deploy.{k} 超出范围 [{lo}, {hi}]")
                    d_cur[k] = val
            if "safe_kv_pool" in d_in:
                d_cur["safe_kv_pool"] = bool(d_in["safe_kv_pool"])
            raw["deploy"] = d_cur

        ka.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        ka.CONFIG_FILE.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        synced = pv.sync_provisioner_config(quiet=True)
        self.accounts.sync_all_configs(raw)
        if "colab_exe" in payload and hasattr(self.accounts, "clear_all_cli_errors"):
            self.accounts.clear_all_cli_errors()
        if raw.get("api_key"):
            key_file = pv.state_dir(ka.load_config()) / "fixed_api_key.txt"
            key_file.parent.mkdir(parents=True, exist_ok=True)
            key_file.write_text(str(raw["api_key"]).strip(), encoding="utf-8")
        self._poll_gateway_once()
        self._record_event("save_config", True, f"配置已保存并同步 ({', '.join(synced or ['无变更'])})")
        self.trigger_remote_refresh()
        return {"ok": True, "synced": synced or [], "config": self.get_config()}

    # ---------- Auto-Update ----------

    def _update_opts(self) -> tuple[str, str, str]:
        raw = _read_json_safe(ka.CONFIG_FILE) or {}
        repo = str(raw.get("update_repo") or DEFAULT_UPDATE_REPO).strip()
        token = str(raw.get("github_token") or "").strip()
        proxy_cfg = str(raw.get("colab_proxy") or "auto").strip()
        proxy_url = proxy_cfg if proxy_cfg and proxy_cfg != "auto" else ""
        return repo, token, proxy_url

    def check_update(self) -> dict[str, Any]:
        repo, token, proxy_url = self._update_opts()
        return self.updater.check(repo, github_token=token, proxy_url=proxy_url)

    def start_update_install(self) -> dict[str, Any]:
        repo, token, proxy_url = self._update_opts()
        return self.updater.start_install(repo, github_token=token, proxy_url=proxy_url)

    def get_update_status(self) -> dict[str, Any]:
        return self.updater.get_status()

    def _prepare_for_inplace_upgrade(self) -> None:
        """Record active background workers & release Qwen4Console.exe file locks before
        Inno Setup overwrites installation binaries (never touches detached colab.exe stream!)."""
        resume_file = app_paths.data_root() / "upgrade_resume.json"
        cfg = ka.load_config()
        ka_pid = ka.get_pid()
        pv_pid = pv.provisioner_pid(cfg)
        wrap_pid = pv.wrapper_pid()
        resume = {
            "keepalive": bool(ka_pid) and not ka.STOP_FILE.exists(),
            "provision": bool(pv_pid or wrap_pid),
            "accounts": self.accounts.collect_upgrade_resume_state(),
            "from_version": APP_VERSION,
        }
        try:
            resume_file.parent.mkdir(parents=True, exist_ok=True)
            resume_file.write_text(json.dumps(resume, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        # Stop ONLY headless Qwen4Console.exe workers (no /T on keepalive so colab.exe stream stays alive)
        for pid in (ka_pid, pv_pid, wrap_pid):
            if pid and pid != os.getpid():
                try:
                    ka.kill_pid(pid, tree=False)
                except Exception:
                    pass
        ka.PID_FILE.unlink(missing_ok=True)
        pv.WRAPPER_PID.unlink(missing_ok=True)

    def resume_post_upgrade_workers(self) -> None:
        """If we just restarted after an in-place upgrade, seamlessly resume previous workers."""
        resume_file = app_paths.data_root() / "upgrade_resume.json"
        if not resume_file.exists():
            return
        try:
            data = json.loads(resume_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
        try:
            resume_file.unlink(missing_ok=True)
        except OSError:
            pass
        if not isinstance(data, dict):
            return

        def _resume_bg() -> None:
            resumed: list[str] = []
            has_multi = bool(self.accounts.list_profiles()) or bool(data.get("accounts"))
            if not has_multi:
                if data.get("keepalive") and not ka.STOP_FILE.exists() and not ka.get_pid():
                    try:
                        rc, _ = self._run_cli_capture("keepalive", ka.SELF, ["start"], timeout=30)
                        if rc == 0:
                            resumed.append("保活守护")
                    except Exception:
                        pass
                if data.get("provision"):
                    cfg = ka.load_config()
                    if not pv.provisioner_pid(cfg) and not pv.wrapper_pid():
                        try:
                            rc, _ = self._run_cli_capture("provision", pv.SELF_SCRIPT, ["start"], timeout=45)
                            if rc == 0:
                                resumed.append("GPU抢占")
                        except Exception:
                            pass
            if data.get("accounts"):
                try:
                    self.accounts.resume_after_upgrade(data["accounts"])
                    resumed.append(f"多账号任务({len(data['accounts'])}个)")
                except Exception:
                    pass
            if resumed:
                self._record_event("post_upgrade_resume", True, f"升级至 v{APP_VERSION} 完成，已自动恢复: {'、'.join(resumed)}")

        threading.Thread(target=_resume_bg, name="post-upgrade-resume", daemon=True).start()

    # ---------- Colab OAuth2 Account Authorization ----------

    def colab_auth_generate_url(self) -> dict[str, Any]:
        cfg = ka.load_config()
        res = ka.oauth_generate_auth_url(cfg)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "生成授权链接失败"}
        with self._lock:
            self._pending_oauth = {
                "auth_url": res["auth_url"],
                "code_verifier": res.get("code_verifier", ""),
                "created_at": time.time(),
            }
        return {
            "ok": True,
            "auth_url": res["auth_url"],
            "redirect_uri": res.get("redirect_uri", ""),
        }

    def colab_auth_open_browser(self) -> dict[str, Any]:
        with self._lock:
            url = str(self._pending_oauth.get("auth_url") or "")
        if not url:
            gen = self.colab_auth_generate_url()
            if not gen.get("ok"):
                return gen
            url = str(gen["auth_url"])
        try:
            webbrowser.open(url)
            return {"ok": True, "auth_url": url, "message": "已在系统默认浏览器打开 Google 授权页面"}
        except Exception as exc:
            return {"ok": False, "error": f"打开浏览器失败: {exc}", "auth_url": url}

    def colab_auth_exchange_code(self, raw_code: str) -> dict[str, Any]:
        code = ka.extract_oauth_code(raw_code)
        if not code:
            return {"ok": False, "error": "请先粘贴浏览器中 Google 返回的授权码"}
        with self._lock:
            verifier = str(self._pending_oauth.get("code_verifier") or "")
        if not verifier:
            return {"ok": False, "error": "请先点击「生成授权链接」，使用该链接完成登录后再粘贴授权码（PKCE 校验需要成对匹配）"}
        cfg = ka.load_config()
        res = ka.oauth_exchange_code(cfg, code, code_verifier=verifier)
        if not res.get("ok"):
            self._record_event("colab_auth_exchange", False, str(res.get("error") or "授权失败"))
            return res
        acct = res.get("account") if isinstance(res.get("account"), dict) else {}
        if res.get("credentials"):
            try:
                self.accounts.save_profile_credentials(res["credentials"], acct)
            except Exception:
                pass
        with self._lock:
            self._pending_oauth = {}
            self._colab_cache["account"] = acct
            self._force_account_refresh = False
        email = str(acct.get("email") or "")
        masked = (email[:2] + "***" + email[email.find("@") - 2:]) if ("@" in email and email.find("@") > 3) else (email or "已授权")
        bal = acct.get("balance_cu")
        bal_str = f" (余额 {bal:.1f} CU)" if bal is not None else ""
        msg = f"Google Colab 授权成功：{masked}{bal_str}"
        self._record_event("colab_auth_exchange", True, msg)
        self.trigger_remote_refresh()
        return {"ok": True, "account": acct, "portable_token": res.get("portable_token", ""), "message": msg}

    # ---------- Multi-Account Pool Operations ----------

    def accounts_bind(
        self,
        raw_input: str,
        *,
        gpus: str = "",
        proxy: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            verifier = str(self._pending_oauth.get("code_verifier") or "")
        res = self.accounts.bind_from_input(
            raw_input,
            code_verifier=verifier,
            gpus=gpus,
            proxy=proxy,
            label=label,
        )
        if not res.get("ok"):
            self._record_event("accounts_bind", False, str(res.get("error") or "绑定失败"))
            return res
        if res.get("mode") == "auth_code":
            with self._lock:
                self._pending_oauth = {}
        acct = res.get("account") if isinstance(res.get("account"), dict) else {}
        prof = res.get("profile") if isinstance(res.get("profile"), dict) else {}
        email = str(prof.get("email") or acct.get("email") or "")
        masked = (email[:2] + "***" + email[email.find("@") - 2:]) if ("@" in email and email.find("@") > 3) else (email or "新账号")
        bal = acct.get("balance_cu")
        bal_str = f" · 剩余 {float(bal):.2f} CU" if bal is not None else ""
        mode_lbl = "跨设备同步令牌导入" if res.get("mode") == "portable_token" else "Google 授权码绑定"
        warning = str(res.get("warning") or "").strip()
        msg = f"{mode_lbl}成功：{masked}{bal_str}"
        if warning:
            msg = f"{msg}（{warning}）"
        try:
            if email and bal is not None and not acct.get("balance_stale"):
                self._push_local_account_balance(ka.load_config(), acct, force=True)
        except Exception:
            pass
        self._record_event("accounts_bind", True, msg)
        self.trigger_remote_refresh()
        return {**res, "message": msg, "warning": warning}

    def accounts_export_token(self, account_id: str) -> dict[str, Any]:
        return self.accounts.export_portable_token(account_id)

    def accounts_update(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        res = self.accounts.update_profile(account_id, payload)
        if res.get("ok"):
            self._record_event("accounts_update", True, f"已更新账号配置 ({account_id})")
        return res

    def accounts_delete(self, account_id: str) -> dict[str, Any]:
        self.scheduler.mark_intentional_stop(account_id)
        res = self.accounts.delete_profile(account_id)
        if res.get("ok"):
            self.scheduler.remove_account(account_id)
            self._record_event("accounts_delete", True, f"已移除账号 ({account_id})")
        return res

    def accounts_action(self, account_id: str, action: str) -> dict[str, Any]:
        with self._action_lock:
            if account_id != "all" and action in ("stop_instance", "nightly", "release_reprovision"):
                self.scheduler.mark_intentional_stop(account_id)
            if account_id == "all":
                res = self.accounts.run_batch_action(action)
            else:
                res = self.accounts.run_account_action(account_id, action)
            self._record_event(f"account:{action}", bool(res.get("ok", True)), str(res.get("message") or res.get("error") or action))
            if action in ("refresh", "refresh_all"):
                cfg_now = ka.load_config()
                for pa in self.accounts.get_accounts_snapshot():
                    ma = pa.get("account") if isinstance(pa.get("account"), dict) else None
                    if isinstance(ma, dict) and ma.get("email") and ma.get("balance_cu") is not None:
                        self._push_local_account_balance(cfg_now, ma, force=True)
                self._poll_gateway_once()
            else:
                self.trigger_remote_refresh()
            return res

    # ---------- Rolling Provisioning & Recovery Scheduler Controls ----------

    def rolling_update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        valid_ids = {p["id"] for p in self.accounts.list_profiles()}
        cfg = self.scheduler.update_config(payload, valid_account_ids=valid_ids)
        msg = (
            f"滚动抢占配置已更新：{'已开启' if cfg['enabled'] else '已关闭'} · "
            f"队列 {len(cfg['account_ids'])} 账号 · 目标 {cfg['target_concurrent']} 台在线"
        )
        self._record_event("rolling_config", True, msg)
        if cfg["enabled"] or cfg["auto_keepalive_enabled"] or cfg["auto_reprovision_on_drop"]:
            self.trigger_remote_refresh()
        return {"ok": True, "config": cfg, "message": msg}

    def rolling_toggle_account(self, account_id: str, selected: bool) -> dict[str, Any]:
        if not self.accounts.get_profile(account_id):
            return {"ok": False, "error": f"账号不存在: {account_id}"}
        cfg = self.scheduler.set_account_selected(account_id, selected)
        msg = f"已{'加入' if selected else '移出'}滚动抢占队列（当前共 {len(cfg['account_ids'])} 个账号）"
        self._record_event("rolling_account", True, msg)
        if cfg.get("enabled"):
            self.trigger_remote_refresh()
        return {"ok": True, "config": cfg, "message": msg}

    def colab_auth_logout(self) -> dict[str, Any]:
        cfg = ka.load_config()
        res = ka.oauth_logout(cfg)
        if not res.get("ok"):
            return res
        with self._lock:
            self._pending_oauth = {}
            self._colab_cache["account"] = {}
        msg = "已清除本机 Google Colab 授权凭据，可重新生成链接授权新账号"
        self._record_event("colab_auth_logout", True, msg)
        self.trigger_remote_refresh()
        return {"ok": True, "message": msg}

    # ---------- Detached Business Actions ----------

    def _build_worker_cmd(self, worker: str, script: Path, args: list[str], *, detached: bool = False) -> list[str]:
        if app_paths.is_frozen():
            return [sys.executable, "--worker", worker] + list(args)
        launcher = ka._python_launcher() if detached else sys.executable
        return [launcher, str(script)] + list(args)

    def _run_cli_capture(self, worker: str, script: Path, args: list[str], timeout: float = 90.0) -> tuple[int, str]:
        cmd = self._build_worker_cmd(worker, script, args, detached=False)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        p = subprocess.run(
            cmd,
            cwd=str(KA_DIR),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=env,
            **ka._no_window_kwargs(),
        )
        stdout_txt = _decode_subprocess_output(p.stdout or b"")
        stderr_txt = _decode_subprocess_output(p.stderr or b"")
        out = (stdout_txt + ("\n" + stderr_txt if stderr_txt else "")).strip()
        return p.returncode, out

    def _spawn_detached_cli(self, worker: str, script: Path, args: list[str]) -> int:
        cmd = self._build_worker_cmd(worker, script, args, detached=True)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        p = subprocess.Popen(
            cmd,
            cwd=str(KA_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **ka._detached_popen_kwargs(),
        )
        return p.pid

    def run_action(self, action: str) -> dict[str, Any]:
        with self._action_lock:
            if action in ("refresh", "refresh_balance", "refresh_soft"):
                cfg_now = ka.load_config()
                force_cu = action != "refresh_soft"
                has_multi = bool(self.accounts.list_profiles())
                acct_now: dict[str, Any] = {}

                def _refresh_accounts_task() -> dict[str, dict[str, Any]]:
                    self._colab_polling = True
                    try:
                        if has_multi:
                            snaps = self.accounts.poll_all_once(force_account_refresh=force_cu)
                            for _aid, msnap in snaps.items():
                                ma = msnap.get("account") if isinstance(msnap, dict) else None
                                if isinstance(ma, dict) and ma.get("email") and ma.get("balance_cu") is not None:
                                    self._push_local_account_balance(cfg_now, ma, force=force_cu)
                            return snaps
                        return {}
                    finally:
                        self._colab_polling = False
                        self._colab_ready = True
                        self._colab_last_done_ts = time.time()

                def _refresh_legacy_task() -> dict[str, Any]:
                    if has_multi:
                        return {}
                    try:
                        a = ka.detect_colab_account(cfg_now, force_refresh=force_cu, ttl_s=60)
                        if isinstance(a, dict):
                            with self._lock:
                                self._colab_cache["account"] = a
                            if a.get("email") and a.get("balance_cu") is not None:
                                self._push_local_account_balance(cfg_now, a, force=force_cu)
                        return a if isinstance(a, dict) else {}
                    except Exception:
                        self._force_account_refresh = True
                        return {}

                with ThreadPoolExecutor(max_workers=3) as pool:
                    fut_gw = pool.submit(self._poll_gateway_once)
                    fut_multi = pool.submit(_refresh_accounts_task)
                    fut_legacy = pool.submit(_refresh_legacy_task)
                    try:
                        acct_now = fut_legacy.result()
                    except Exception:
                        acct_now = {}
                    try:
                        fut_multi.result()
                    except Exception:
                        pass
                    try:
                        fut_gw.result()
                    except Exception:
                        pass

                if action == "refresh_soft":
                    return {"ok": True, "message": "已同步最新节点与账号状态"}
                if action == "refresh":
                    msg = "已刷新节点、账号剩余积分与远端 Colab 状态"
                else:
                    bal = acct_now.get("balance_cu")
                    bal_tip = f"（本机账号余额 {float(bal):.2f} CU）" if bal is not None else ""
                    msg = f"已刷新在线节点与账号实时剩余积分{bal_tip}"
                ev = self._record_event(action, True, msg)
                return {"ok": True, "message": ev["message"]}

            if action == "keepalive_start":
                rc, out = self._run_cli_capture("keepalive", ka.SELF, ["start"], timeout=30)
                ok = rc == 0
                msg = out.splitlines()[0] if out else ("保活已启动" if ok else f"启动失败 (rc={rc})")
                self._record_event(action, ok, msg)
                self.trigger_remote_refresh()
                return {"ok": ok, "message": msg, "detail": out}

            if action == "keepalive_stop":
                rc, out = self._run_cli_capture("keepalive", ka.SELF, ["stop"], timeout=30)
                ok = rc == 0
                msg = "已手动停止保活（自动守护已暂停，不会重启）" if ok else f"停止失败 (rc={rc})"
                self._record_event(action, ok, msg)
                return {"ok": ok, "message": msg, "detail": out}

            if action == "keepalive_now":
                pid = self._spawn_detached_cli("keepalive", ka.SELF, ["now"])
                msg = f"已触发立即保活 + Hello 探测 (PID {pid})，请查看保活日志"
                self._record_event(action, True, msg)
                self.trigger_remote_refresh()
                return {"ok": True, "message": msg}

            if action == "provision_start":
                rc, out = self._run_cli_capture("provision", pv.SELF_SCRIPT, ["start"], timeout=45)
                ok = rc == 0
                msg = out.splitlines()[0] if out else ("已启动全自动抢占流水线" if ok else f"启动失败 (rc={rc})")
                self._record_event(action, ok, msg)
                self.trigger_remote_refresh()
                return {"ok": ok, "message": msg, "detail": out}

            if action == "provision_stop":
                rc, out = self._run_cli_capture("provision", pv.SELF_SCRIPT, ["stop"], timeout=30)
                ok = rc == 0
                msg = out.splitlines()[0] if out else ("已停止抢占任务" if ok else f"停止失败 (rc={rc})")
                self._record_event(action, ok, msg)
                return {"ok": ok, "message": msg, "detail": out}

            if action == "deploy_now":
                if self._is_manual_deploy_running():
                    return {"ok": False, "message": "已有部署任务正在后台执行，请查看部署日志"}
                pid = self._spawn_detached_cli("provision", pv.SELF_SCRIPT, ["deploy"])
                with self._lock:
                    self._deploy_proc_pid = pid
                gw_en = bool(ka.load_config().get("gateway_enabled", True))
                label = "一键部署并接入网关" if gw_en else "一键单机部署 (Cloudflare 直连)"
                msg = f"已在后台启动{label} (PID {pid})，请查看部署日志"
                self._record_event(action, True, msg)
                return {"ok": True, "message": msg}

            if action == "nightly":
                pid = self._spawn_detached_cli("provision", pv.SELF_SCRIPT, ["nightly"])
                msg = f"已在后台启动收工流程：归档 + 停旧实例 + 抢占新实例 (PID {pid})"
                self._record_event(action, True, msg)
                self.trigger_remote_refresh()
                return {"ok": True, "message": msg}

            if action == "stop_instance":
                rc, out = self._run_cli_capture("provision", pv.SELF_SCRIPT, ["stop-instance"], timeout=100)
                ok = rc == 0
                msg = out.splitlines()[-1] if out else ("已停止当前 Colab 实例" if ok else f"停止实例失败 (rc={rc})")
                self._record_event(action, ok, msg)
                self.trigger_remote_refresh()
                return {"ok": ok, "message": msg, "detail": out}

            if action == "open_logs_dir":
                _open_path_in_os(KA_DIR)
                return {"ok": True, "message": f"已打开目录: {KA_DIR}"}

            if action == "open_keys_dir":
                kdir = Path(ka.load_config()["provisioner_dir"]) / "keys"
                kdir.mkdir(parents=True, exist_ok=True)
                _open_path_in_os(kdir)
                return {"ok": True, "message": f"已打开密钥目录: {kdir}"}

            raise ValueError(f"未知操作: {action}")
