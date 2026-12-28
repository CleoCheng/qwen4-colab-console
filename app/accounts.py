#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Multi-account Google Colab profile manager for Qwen4 GPU Operations Console.

Each bound Google account lives in an isolated directory under `<data_root>/accounts/<id>/`:
  - profile.json          : display label, email, per-account GPU / proxy overrides
  - credentials.json      : Google OAuth2 authorized_user ADC JSON (portable across devices!)
  - home/                 : isolated USERPROFILE/HOME -> .config/colab-cli/sessions.json
  - keepalive/            : isolated colab_config.json, keepalive/stream/provision PIDs & logs
  - provisioner_state/    : isolated provisioner status/success/deploy logs & deploy_config.json

This allows N Google Colab accounts to run concurrent provisioning, headless model deployment,
gateway registration (via the dynamic port pool), and independent keepalive loops on the SAME
machine without ever colliding on Windows Credential Manager or sessions.json.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from app import paths as app_paths


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_iso_ts(val: Any) -> float:
    s = str(val or "").strip()
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict[str, Any], *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if private and os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    tmp.replace(path)


def _slugify_account_id(email: str, fallback_seed: str = "") -> str:
    raw = str(email or "").strip().lower()
    if raw:
        slug = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
        if len(slug) > 40:
            h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
            slug = f"{slug[:31]}_{h}"
        if slug:
            return slug
    seed = fallback_seed or str(time.time_ns())
    return "acct_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:10]


def _read_pid_alive(pid_path: Path, ka_mod: Any, *, expected_names: Optional[tuple[str, ...]] = None) -> Optional[int]:
    if not pid_path.exists():
        return None
    try:
        pid = int(pid_path.read_text(encoding="utf-8-sig").strip())
    except (OSError, ValueError):
        return None
    if ka_mod.pid_running(pid, expected_names=expected_names):
        return pid
    return None


class AccountPoolManager:
    """Manages multiple isolated Google Colab account profiles & concurrent workers."""

    def __init__(
        self,
        *,
        ka_mod: Any,
        pv_mod: Any,
        accounts_root: Optional[Path] = None,
        shared_prov_dir: Optional[Path] = None,
        build_worker_cmd: Callable[[str, Path, list[str], bool], list[str]],
        decode_output: Callable[[bytes], str],
    ) -> None:
        self._ka = ka_mod
        self._pv = pv_mod
        self._root = Path(accounts_root) if accounts_root else app_paths.accounts_dir()
        self._shared_pv_dir = Path(shared_prov_dir) if shared_prov_dir else app_paths.provisioner_dir()
        self._build_worker_cmd = build_worker_cmd
        self._decode_output = decode_output
        self._lock = threading.RLock()
        self._runtime_cache: dict[str, dict[str, Any]] = {}
        self._polling_ids: set[str] = set()
        self._migrated_checked = False
        self._root.mkdir(parents=True, exist_ok=True)
        self._load_disk_runtime_caches()

    def _load_disk_runtime_caches(self) -> None:
        """Warm-load last persisted per-account runtime snapshots so restarts render real structure
        immediately instead of flashing empty '待命', while keeping `synced=False` until live verified."""
        now = time.time()
        for meta in self.list_profiles():
            aid = meta.get("id")
            if not aid:
                continue
            pdir = self.profile_dir(aid)
            ka_dir = pdir / "keepalive"
            raw = _read_json(ka_dir / "runtime_snapshot_cache.json")
            if not isinstance(raw, dict):
                continue
            cached_at = float(raw.get("cached_at") or 0.0)
            if cached_at > 0 and (now - cached_at) > 86400.0:
                continue
            acct_info = raw.get("account") if isinstance(raw.get("account"), dict) else None
            if not acct_info:
                acct_info = _read_json(ka_dir / "colab_account_cache.json") or {"email": meta.get("email", "")}
            sessions = raw.get("sessions") if isinstance(raw.get("sessions"), list) else []
            with self._lock:
                self._runtime_cache[aid] = {
                    "sessions": sessions,
                    "kernel_state": str(raw.get("kernel_state") or ("IDLE" if sessions else "NONE")),
                    "kernel_detail": str(raw.get("kernel_detail") or ""),
                    "conns": raw.get("conns"),
                    "account": acct_info,
                    "error": "",
                    "updated_at": str(raw.get("updated_at") or ""),
                    "cached_at": cached_at,
                    "synced": False,
                    "from_cache": True,
                }

    def get_sync_state(self, profiles: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
        profs = profiles if profiles is not None else self.list_profiles()
        ids = [str(p.get("id") or "") for p in profs if p.get("id")]
        with self._lock:
            synced_cnt = sum(1 for aid in ids if bool((self._runtime_cache.get(aid) or {}).get("synced")))
            polling_active = [aid for aid in ids if aid in self._polling_ids]
            syncing_cnt = sum(
                1
                for aid in ids
                if (aid in self._polling_ids) or not bool((self._runtime_cache.get(aid) or {}).get("synced"))
            )
        return {
            "total": len(ids),
            "synced_count": synced_cnt,
            "syncing_count": syncing_cnt,
            "all_synced": (len(ids) == 0) or (synced_cnt >= len(ids)),
            "polling_ids": sorted(polling_active),
        }

    @property
    def root(self) -> Path:
        return self._root

    def profile_dir(self, account_id: str) -> Path:
        clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(account_id or "").strip())
        if not clean:
            raise ValueError("无效的账号 ID")
        return self._root / clean

    def list_profiles(self) -> list[dict[str, Any]]:
        profiles: list[dict[str, Any]] = []
        if not self._root.is_dir():
            return profiles
        for d in sorted(self._root.iterdir()):
            if not d.is_dir():
                continue
            meta = _read_json(d / "profile.json")
            if not meta:
                continue
            meta.setdefault("id", d.name)
            meta.setdefault("email", "")
            meta.setdefault("label", "")
            meta.setdefault("gpus", "")
            meta.setdefault("proxy", "")
            meta.setdefault("enabled", True)
            profiles.append(meta)
        return profiles

    def get_profile(self, account_id: str) -> Optional[dict[str, Any]]:
        try:
            pdir = self.profile_dir(account_id)
        except ValueError:
            return None
        meta = _read_json(pdir / "profile.json")
        if not meta:
            return None
        meta.setdefault("id", pdir.name)
        return meta

    def _effective_shared_prov_dir(self, global_cfg: Optional[dict[str, Any]] = None) -> Path:
        cfg = global_cfg or self._ka.load_config()
        raw = str(cfg.get("provisioner_dir") or "").strip()
        if raw:
            p = Path(raw).expanduser()
            if p.exists():
                return p
        return self._shared_pv_dir

    def sync_profile_config(self, account_id: str, raw_global_cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Write/refresh an account profile's isolated colab_config.json from global settings."""
        pdir = self.profile_dir(account_id)
        profile = _read_json(pdir / "profile.json")
        if not profile:
            raise ValueError(f"账号不存在: {account_id}")

        raw_global = dict(raw_global_cfg) if isinstance(raw_global_cfg, dict) else (_read_json(self._ka.CONFIG_FILE) or {})
        eff_global = self._ka.load_config()
        shared_pv = self._effective_shared_prov_dir(eff_global)

        ka_dir = pdir / "keepalive"
        home_dir = pdir / "home"
        pstate_dir = pdir / "provisioner_state"
        cred_file = pdir / "credentials.json"
        for d in (ka_dir, home_dir, pstate_dir):
            d.mkdir(parents=True, exist_ok=True)

        cfg = copy.deepcopy(raw_global)
        cfg["session"] = ""
        raw_exe = str(raw_global.get("colab_exe") or "").strip()
        norm_exe = (
            self._ka.normalize_colab_exe_path(raw_exe)
            if hasattr(self._ka, "normalize_colab_exe_path")
            else raw_exe
        )
        cfg["colab_exe"] = norm_exe or str(eff_global.get("colab_exe") or "")
        cfg["colab_auth"] = "adc"
        cfg["colab_home"] = str(home_dir)
        cfg["colab_credentials_file"] = str(cred_file)
        email = str(profile.get("email") or "").strip()
        cfg["colab_account"] = email
        host_tag = socket.gethostname()
        email_prefix = email.split("@", 1)[0] if "@" in email else account_id
        cfg["node_label"] = str(profile.get("label") or "").strip() or f"{host_tag}-{email_prefix}"
        cfg["provisioner_dir"] = str(shared_pv)
        cfg["provisioner_state_dir"] = str(pstate_dir)
        cfg.setdefault("keepalive_stream_cmd", self._ka.DEF_STREAM_CMD)

        # Per-account proxy override (empty = inherit global; "direct" = force direct)
        acct_proxy = str(profile.get("proxy") or "").strip()
        if acct_proxy:
            cfg["colab_proxy"] = "" if acct_proxy.lower() in ("direct", "none", "off") else acct_proxy

        # Per-account GPU target override (empty = inherit global)
        prov = dict(cfg.get("provision") or {}) if isinstance(cfg.get("provision"), dict) else {}
        prov["auth"] = "adc"
        acct_gpus = str(profile.get("gpus") or "").strip()
        if acct_gpus:
            prov["gpus"] = acct_gpus
            # Keep only matching gpu_rounds keys when user overrides target GPUs
            wanted = {g.strip().upper() for g in acct_gpus.split(",") if g.strip()}
            old_rounds = prov.get("gpu_rounds")
            if isinstance(old_rounds, dict):
                kept = {k: v for k, v in old_rounds.items() if str(k).strip().upper() in wanted and int(v or 0) > 0}
                if kept:
                    prov["gpu_rounds"] = kept
                else:
                    prov.pop("gpu_rounds", None)
        cfg["provision"] = prov

        _write_json(ka_dir / "colab_config.json", cfg)
        return cfg

    def sync_all_configs(self, raw_global_cfg: Optional[dict[str, Any]] = None) -> None:
        raw = raw_global_cfg if isinstance(raw_global_cfg, dict) else (_read_json(self._ka.CONFIG_FILE) or {})
        for prof in self.list_profiles():
            try:
                self.sync_profile_config(prof["id"], raw)
            except Exception:
                pass

    def _build_runtime_cfg(self, account_id: str) -> dict[str, Any]:
        """Build an in-memory resolved config dict compatible with ka.run_colab / ka.detect_colab_account."""
        pdir = self.profile_dir(account_id)
        ka_cfg_path = pdir / "keepalive" / "colab_config.json"
        if not ka_cfg_path.exists():
            self.sync_profile_config(account_id)
        raw = _read_json(ka_cfg_path) or {}
        base = dict(self._ka.load_config())

        proxy_mode = raw.get("colab_proxy", base.get("proxy_mode", "auto"))
        if not isinstance(proxy_mode, str):
            proxy_mode = "auto"
        vps_proxy = str(raw.get("vps_proxy_url") or base.get("vps_proxy") or "").strip()
        proxy_env, proxy_desc = self._ka.resolve_proxy_env(proxy_mode.strip(), vps_proxy)

        pstate = Path(str(raw.get("provisioner_state_dir") or (pdir / "provisioner_state")))
        session = str(raw.get("session") or "").strip()
        if not session:
            sj = _read_json(pstate / "success.json") or {}
            session = str((sj.get("session") or {}).get("name") or "auto-g4").strip()

        raw_exe = str(raw.get("colab_exe") or "").strip()
        norm_exe = (
            self._ka.normalize_colab_exe_path(raw_exe)
            if hasattr(self._ka, "normalize_colab_exe_path")
            else raw_exe
        )
        base.update(
            {
                "session": session,
                "colab_exe": norm_exe or str(base.get("colab_exe") or ""),
                "colab_auth": "adc",
                "colab_home": str(raw.get("colab_home") or (pdir / "home")),
                "colab_credentials_file": str(raw.get("colab_credentials_file") or (pdir / "credentials.json")),
                "colab_account": str(raw.get("colab_account") or "").strip(),
                "node_label": str(raw.get("node_label") or "").strip(),
                "provisioner_dir": str(raw.get("provisioner_dir") or base.get("provisioner_dir") or self._shared_pv_dir),
                "provisioner_state_dir": str(pstate),
                "proxy_mode": proxy_mode.strip(),
                "proxy_env": proxy_env,
                "proxy_desc": proxy_desc,
                "provision": raw.get("provision") if isinstance(raw.get("provision"), dict) else base.get("provision", {}),
            }
        )
        return base

    def save_profile_credentials(
        self,
        credentials: dict[str, Any],
        account_info: dict[str, Any],
        *,
        gpus: str = "",
        proxy: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        norm = self._ka.normalize_authorized_user_creds(credentials)
        if not norm:
            raise ValueError("凭证缺少 refresh_token / client_id / client_secret")
        email = str((account_info or {}).get("email") or "").strip()
        acct_id = _slugify_account_id(email, fallback_seed=norm["refresh_token"])
        pdir = self.profile_dir(acct_id)
        existing = _read_json(pdir / "profile.json") or {}
        now = _now_iso()

        meta = {
            "id": acct_id,
            "email": email or existing.get("email") or acct_id,
            "label": str(label).strip() if label else str(existing.get("label") or "").strip(),
            "gpus": str(gpus).strip() if gpus else str(existing.get("gpus") or "").strip(),
            "proxy": str(proxy).strip() if proxy else str(existing.get("proxy") or "").strip(),
            "enabled": bool(existing.get("enabled", True)),
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
        }
        for sub in ("home", "keepalive", "provisioner_state"):
            (pdir / sub).mkdir(parents=True, exist_ok=True)
        _write_json(pdir / "credentials.json", norm, private=True)
        _write_json(pdir / "profile.json", meta)
        missing_scopes = (
            self._ka.inspect_credentials_scopes(norm)
            if hasattr(self._ka, "inspect_credentials_scopes")
            else []
        )
        if isinstance(account_info, dict) and (
            account_info.get("email")
            or account_info.get("balance_cu") is not None
            or account_info.get("auth_status")
            or missing_scopes
        ):
            acct_cache = dict(account_info)
            acct_cache.setdefault("fetched_at", round(time.time(), 1))
            acct_cache.setdefault("checked_at", round(time.time(), 1))
            acct_cache["missing_scopes"] = list(missing_scopes)
            acct_cache.setdefault("balance_stale", False)
            _write_json(pdir / "keepalive" / "colab_account_cache.json", acct_cache)
            with self._lock:
                cur = dict(self._runtime_cache.get(acct_id) or {})
                cur["account"] = acct_cache
                cur["updated_at"] = now
                self._runtime_cache[acct_id] = cur

        # Clear stale blocked_auth status when user re-authorizes with a valid token
        if (account_info or {}).get("auth_status") != "unauthorized":
            pstate = pdir / "provisioner_state"
            st_p = pstate / "status.json"
            old_st = _read_json(st_p)
            if isinstance(old_st, dict) and old_st.get("state") == "blocked_auth":
                old_st["state"] = "reauthorized"
                old_st["last_error"] = ""
                old_st["last_event"] = "已重新授权，可重新启动抢占"
                old_st["consecutive_timeouts"] = 0
                try:
                    _write_json(st_p, old_st)
                except OSError:
                    pass
            pipe_p = pstate / "pipeline_status.json"
            old_pipe = _read_json(pipe_p)
            if isinstance(old_pipe, dict) and old_pipe.get("phase") == "blocked_auth":
                old_pipe["phase"] = "idle"
                old_pipe["error"] = ""
                try:
                    _write_json(pipe_p, old_pipe)
                except OSError:
                    pass

        self.sync_profile_config(acct_id)
        return meta

    def ensure_migrated_from_keyring(self) -> Optional[dict[str, Any]]:
        """On first launch with an empty multi-account pool, auto-import any existing OS keyring account."""
        with self._lock:
            if self._migrated_checked:
                return None
            self._migrated_checked = True
        marker = self._root / ".migrated_keyring"
        if marker.exists() or self.list_profiles():
            return None
        try:
            cfg = self._ka.load_config()
            creds = self._ka.oauth_read_keyring_credentials(cfg)
            if not creds:
                return None
            val = self._ka.oauth_validate_credentials(cfg, creds)
            acct = val.get("account") if (val.get("ok") and isinstance(val.get("account"), dict)) else {}
            if not acct.get("email"):
                cached = _read_json(self._ka.ACCOUNT_CACHE) or {}
                if cached.get("email"):
                    acct = cached
            meta = self.save_profile_credentials(creds, acct)
            marker.write_text(f"migrated {meta['id']} at {_now_iso()}\n", encoding="utf-8")
            return meta
        except Exception:
            return None

    def bind_from_input(
        self,
        raw_input: str,
        *,
        code_verifier: str = "",
        gpus: str = "",
        proxy: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        """Unified 1-box binder: auto-detects cross-device reusable token (`qwen4-auth-v1:...` / JSON)
        vs. one-time Google OAuth2 authorization code (`4/0A...` or callback URL)."""
        text = str(raw_input or "").strip()
        if not text:
            return {"ok": False, "error": "请输入 Google 授权码 (4/0A...) 或跨设备同步令牌 (qwen4-auth-v1:...)"}

        cfg = self._ka.load_config()
        # 1. Try cross-device portable token / raw authorized_user JSON first
        try:
            decoded_creds = self._ka.decode_portable_token(text)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        if decoded_creds is not None:
            res = self._ka.oauth_validate_credentials(cfg, decoded_creds)
            if not res.get("ok"):
                return res
            meta = self.save_profile_credentials(
                res["credentials"],
                res.get("account") or {},
                gpus=gpus,
                proxy=proxy,
                label=label,
            )
            return {
                "ok": True,
                "mode": "portable_token",
                "profile": meta,
                "account": res.get("account") or {},
                "portable_token": res.get("portable_token") or "",
                "missing_scopes": list(res.get("missing_scopes") or []),
                "warning": str(res.get("warning") or ""),
            }

        # 2. Otherwise exchange one-time Google authorization code via PKCE
        if not code_verifier:
            return {
                "ok": False,
                "error": "请先点击「生成/刷新授权链接」打开 Google 授权页获取授权码，或直接粘贴跨设备同步令牌 (qwen4-auth-v1:...)。",
            }
        res = self._ka.oauth_exchange_code_to_creds(cfg, text, code_verifier=code_verifier, save_keyring=False)
        if not res.get("ok"):
            return res
        meta = self.save_profile_credentials(
            res["credentials"],
            res.get("account") or {},
            gpus=gpus,
            proxy=proxy,
            label=label,
        )
        return {
            "ok": True,
            "mode": "auth_code",
            "profile": meta,
            "account": res.get("account") or {},
            "portable_token": res.get("portable_token") or "",
            "missing_scopes": list(res.get("missing_scopes") or []),
            "warning": str(res.get("warning") or ""),
        }

    def export_portable_token(self, account_id: str) -> dict[str, Any]:
        pdir = self.profile_dir(account_id)
        meta = _read_json(pdir / "profile.json")
        creds = _read_json(pdir / "credentials.json")
        if not meta or not creds:
            return {"ok": False, "error": "找不到该账号的授权凭证"}
        try:
            tok = self._ka.encode_portable_token(creds)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "account_id": account_id, "email": meta.get("email", ""), "portable_token": tok}

    def update_profile(self, account_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        pdir = self.profile_dir(account_id)
        meta = _read_json(pdir / "profile.json")
        if not meta:
            return {"ok": False, "error": f"账号不存在: {account_id}"}
        if "label" in updates:
            meta["label"] = str(updates["label"] or "").strip()[:48]
        if "gpus" in updates:
            meta["gpus"] = str(updates["gpus"] or "").strip()[:64]
        if "proxy" in updates:
            meta["proxy"] = str(updates["proxy"] or "").strip()[:200]
        if "enabled" in updates:
            meta["enabled"] = bool(updates["enabled"])
        meta["updated_at"] = _now_iso()
        _write_json(pdir / "profile.json", meta)
        self.sync_profile_config(account_id)
        return {"ok": True, "profile": meta}

    def delete_profile(self, account_id: str) -> dict[str, Any]:
        pdir = self.profile_dir(account_id)
        if not pdir.exists():
            return {"ok": False, "error": f"账号不存在: {account_id}"}
        # Stop any running workers for this account first
        for act in ("provision_stop", "keepalive_stop"):
            try:
                self.run_account_action(account_id, act)
            except Exception:
                pass
        shutil.rmtree(pdir, ignore_errors=True)
        with self._lock:
            self._runtime_cache.pop(account_id, None)
        return {"ok": True, "deleted": account_id}

    # ---------- Per-Account Worker Execution ----------

    def _worker_env(self, account_id: str) -> dict[str, str]:
        pdir = self.profile_dir(account_id)
        env = os.environ.copy()
        env["QWEN4_WORK_DIR"] = str(pdir / "keepalive")
        env["QWEN4_PROVISIONER_DIR"] = str(self._effective_shared_prov_dir())
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def _run_profile_cli_capture(
        self,
        account_id: str,
        worker: str,
        script: Path,
        args: list[str],
        timeout: int = 45,
    ) -> tuple[int, str]:
        pdir = self.profile_dir(account_id)
        cmd = self._build_worker_cmd(worker, script, args, False)
        p = subprocess.run(
            cmd,
            cwd=str(pdir / "keepalive"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=self._worker_env(account_id),
            **self._ka._no_window_kwargs(),
        )
        stdout_txt = self._decode_output(p.stdout or b"")
        stderr_txt = self._decode_output(p.stderr or b"")
        out = (stdout_txt + ("\n" + stderr_txt if stderr_txt else "")).strip()
        return p.returncode, out

    def _spawn_profile_detached(self, account_id: str, worker: str, script: Path, args: list[str]) -> int:
        pdir = self.profile_dir(account_id)
        cmd = self._build_worker_cmd(worker, script, args, True)
        p = subprocess.Popen(
            cmd,
            cwd=str(pdir / "keepalive"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self._worker_env(account_id),
            **self._ka._detached_popen_kwargs(),
        )
        return p.pid

    def run_account_action(self, account_id: str, action: str) -> dict[str, Any]:
        meta = self.get_profile(account_id)
        if not meta:
            return {"ok": False, "error": f"账号不存在: {account_id}"}
        self.sync_profile_config(account_id)
        email = meta.get("email") or account_id

        if action == "refresh":
            info = self.poll_account_once(account_id, force_account_refresh=True)
            bal = (info.get("account") or {}).get("balance_cu")
            bal_s = f"（余额 {float(bal):.2f} CU）" if bal is not None else ""
            return {"ok": True, "message": f"已刷新账号 {email} 状态{bal_s}", "snapshot": info}

        if action == "provision_start":
            rc, out = self._run_profile_cli_capture(account_id, "provision", self._pv.SELF_SCRIPT, ["start"], timeout=45)
            ok = rc == 0
            line0 = out.splitlines()[0] if out else ("已启动抢占流水线" if ok else f"启动失败 (rc={rc})")
            return {"ok": ok, "message": f"[{email}] {line0}", "detail": out}

        if action == "provision_stop":
            rc, out = self._run_profile_cli_capture(account_id, "provision", self._pv.SELF_SCRIPT, ["stop"], timeout=30)
            ok = rc == 0
            line0 = out.splitlines()[0] if out else ("已停止抢占" if ok else f"停止失败 (rc={rc})")
            return {"ok": ok, "message": f"[{email}] {line0}", "detail": out}

        if action == "deploy_now":
            pid = self._spawn_profile_detached(account_id, "provision", self._pv.SELF_SCRIPT, ["deploy"])
            return {"ok": True, "message": f"[{email}] 已在后台启动一键部署 (PID {pid})"}

        if action in ("nightly", "release_reprovision"):
            pid = self._spawn_profile_detached(account_id, "provision", self._pv.SELF_SCRIPT, ["nightly"])
            return {"ok": True, "message": f"[{email}] 已启动释放当前实例并立即重新抢占 (PID {pid})"}

        if action == "stop_instance":
            rc, out = self._run_profile_cli_capture(account_id, "provision", self._pv.SELF_SCRIPT, ["stop-instance"], timeout=100)
            ok = rc == 0
            if ok:
                try:
                    self.poll_account_once(account_id, force_account_refresh=False)
                except Exception:
                    with self._lock:
                        cached = self._runtime_cache.get(account_id)
                        if isinstance(cached, dict):
                            cached["sessions"] = []
                            cached["kernel_state"] = "NONE"
            last = out.splitlines()[-1] if out else ("已立即释放实例" if ok else f"释放失败 (rc={rc})")
            return {"ok": ok, "message": f"[{email}] {last}", "detail": out}

        if action == "keepalive_start":
            rc, out = self._run_profile_cli_capture(account_id, "keepalive", self._ka.SELF, ["start"], timeout=30)
            ok = rc == 0
            line0 = out.splitlines()[0] if out else ("保活已启动" if ok else f"启动失败 (rc={rc})")
            return {"ok": ok, "message": f"[{email}] {line0}", "detail": out}

        if action == "keepalive_stop":
            rc, out = self._run_profile_cli_capture(account_id, "keepalive", self._ka.SELF, ["stop"], timeout=30)
            ok = rc == 0
            return {"ok": ok, "message": f"[{email}] 已手动停止保活" if ok else f"[{email}] 停止保活失败 (rc={rc})", "detail": out}

        if action == "keepalive_now":
            pid = self._spawn_profile_detached(account_id, "keepalive", self._ka.SELF, ["now"])
            return {"ok": True, "message": f"[{email}] 已触发立即保活探测 (PID {pid})"}

        if action == "keepalive_cleanup":
            rc, out = self._run_profile_cli_capture(account_id, "provision", self._pv.SELF_SCRIPT, ["cleanup-keepalive"], timeout=30)
            ok = rc == 0
            return {"ok": ok, "message": f"[{email}] 已自动清理空转保活" if ok else f"[{email}] 清理保活失败 (rc={rc})", "detail": out}

        raise ValueError(f"未知账号操作: {action}")

    def run_batch_action(self, action: str) -> dict[str, Any]:
        profiles = [p for p in self.list_profiles() if p.get("enabled", True)]
        if not profiles:
            return {"ok": False, "message": "账号池暂无已绑定的账号，请先点击「+ 绑定账号」添加至少一个 Google 账号。"}

        action_map = {
            "provision_start_all": "provision_start",
            "provision_stop_all": "provision_stop",
            "keepalive_start_all": "keepalive_start",
            "keepalive_stop_all": "keepalive_stop",
            "refresh_all": "refresh",
        }
        single_act = action_map.get(action)
        if not single_act:
            raise ValueError(f"未知批量操作: {action}")

        if action == "refresh_all":
            self.poll_all_once(force_account_refresh=True)
            return {
                "ok": True,
                "message": f"已并发刷新全部 {len(profiles)} 个账号状态与实时积分",
                "results": [{"account_id": p["id"], "email": p.get("email", ""), "ok": True} for p in profiles],
                "skipped": 0,
            }

        snap_by_id = {x["id"]: x for x in self.get_accounts_snapshot()}
        targets: list[dict[str, Any]] = []
        skipped = 0
        for prof in profiles:
            st = snap_by_id.get(prof["id"]) or {}
            has_sess = len(st.get("sessions") or []) > 0
            pv_info = st.get("provision") or {}
            acct_i = st.get("account") or {}
            is_prov = bool(pv_info.get("provisioning"))
            is_dep = bool((st.get("deploy") or {}).get("deploying"))
            ka_on = bool((st.get("keepalive") or {}).get("running"))
            is_auth_err = (
                acct_i.get("auth_status") == "unauthorized"
                or pv_info.get("state") == "blocked_auth"
                or pv_info.get("phase") == "blocked_auth"
            )

            if action == "provision_start_all" and (has_sess or is_prov or is_dep or is_auth_err):
                skipped += 1
                continue
            if action == "provision_stop_all" and not is_prov:
                skipped += 1
                continue
            if action == "keepalive_start_all" and (not has_sess or is_dep or ka_on):
                skipped += 1
                continue
            if action == "keepalive_stop_all" and not ka_on:
                skipped += 1
                continue
            targets.append(prof)

        if not targets:
            empty_msgs = {
                "provision_start_all": f"全部 {len(profiles)} 个账号均已在线或在抢占/部署中，无需重复启动",
                "provision_stop_all": "当前没有正在抢占轮询的账号",
                "keepalive_start_all": "所有在线实例均已开启保活（或当前暂无在线实例）",
                "keepalive_stop_all": "当前没有正在运行中的保活任务",
            }
            return {"ok": True, "message": empty_msgs.get(action, "无可执行的账号"), "results": [], "skipped": skipped}

        results: list[dict[str, Any]] = []
        ok_cnt = 0
        for idx, prof in enumerate(targets):
            if single_act == "provision_start" and idx > 0:
                time.sleep(0.6)
            res = self.run_account_action(prof["id"], single_act)
            if res.get("ok"):
                ok_cnt += 1
            results.append({"account_id": prof["id"], "email": prof.get("email", ""), **res})

        skip_note = f"（已智能跳过 {skipped} 个不需操作的账号）" if skipped > 0 else ""
        return {
            "ok": ok_cnt > 0 or len(targets) == 0,
            "message": f"批量执行完成：{ok_cnt}/{len(targets)} 个账号成功{skip_note}",
            "results": results,
            "skipped": skipped,
        }

    # ---------- Concurrent Polling & Snapshot ----------

    def poll_account_once(self, account_id: str, *, force_account_refresh: bool = False) -> dict[str, Any]:
        pdir = self.profile_dir(account_id)
        cfg = self._build_runtime_cfg(account_id)
        ka_dir = pdir / "keepalive"

        with self._lock:
            self._polling_ids.add(account_id)
        try:
            sessions_list: list[dict[str, str]] = []
            sess_err = ""
            acct_info: dict[str, Any] = {}

            def _fetch_sessions() -> tuple[list[dict[str, str]], str]:
                s_list: list[dict[str, str]] = []
                err = ""
                try:
                    active = self._ka.list_sessions(cfg)
                    if active is None:
                        err = (
                            str(cfg.get("_last_list_sessions_error") or "").strip()
                            or "查询会话失败（检查代理或凭证）"
                        )
                    else:
                        for name, hw, ep in active:
                            s_list.append({"name": name, "hardware": hw, "endpoint": ep})
                except Exception as exc:
                    err = f"{type(exc).__name__}: {exc}"
                return s_list, err

            pstate = pdir / "provisioner_state"
            cur_prov_st = _read_json(pstate / "status.json") or {}
            cur_pipe_st = _read_json(pstate / "pipeline_status.json") or {}
            had_blocked_auth = (
                cur_prov_st.get("state") == "blocked_auth"
                or cur_pipe_st.get("phase") == "blocked_auth"
            )

            def _fetch_account() -> dict[str, Any]:
                try:
                    return self._ka.detect_colab_account(
                        cfg,
                        force_refresh=bool(force_account_refresh or had_blocked_auth),
                        ttl_s=60,
                        cache_path=ka_dir / "colab_account_cache.json",
                    )
                except Exception:
                    return _read_json(ka_dir / "colab_account_cache.json") or {}

            # Run session listing and CU balance query concurrently (saves ~2s per account when cache refreshes)
            with ThreadPoolExecutor(max_workers=2) as sub_pool:
                fut_sess = sub_pool.submit(_fetch_sessions)
                fut_acct = sub_pool.submit(_fetch_account)
                sessions_list, sess_err = fut_sess.result()

                k_state = "NONE"
                k_detail = "暂无活跃 Colab 实例"
                conns = None
                if sessions_list:
                    try:
                        tmp_cfg = dict(cfg)
                        tmp_cfg["session"] = sessions_list[0]["name"]
                        # Fast path: query Jupyter runtime proxy directly via HTTP (~0.3s, 0 subprocesses)
                        # instead of spawning `colab status` (~2.0s subprocess) before doing the same HTTP check.
                        rst, rdetail = (None, "")
                        if hasattr(self._ka, "get_remote_kernel_status"):
                            try:
                                rst, rdetail = self._ka.get_remote_kernel_status(tmp_cfg)
                            except Exception:
                                rst, rdetail = (None, "")
                        if rst in ("BUSY", "IDLE") or rst:
                            k_state, k_detail = rst, rdetail
                        else:
                            k_state, k_detail = self._ka.get_status_follow(tmp_cfg, force_remote=True)
                        conns = self._ka._extract_remote_conns(k_detail)
                    except Exception as exc:
                        k_state = "ERR"
                        k_detail = f"{type(exc).__name__}: {exc}"
                elif sess_err:
                    k_state = "ERR"
                    k_detail = sess_err

                acct_info = fut_acct.result()

            # Auto-heal stale blocked_cli_error markers once `colab sessions` executes cleanly (rc=0)
            if not sess_err:
                self._clear_stale_cli_error(pstate)
                if not sessions_list:
                    self._clear_stale_session_limit(pstate)
                if hasattr(self._ka, "relax_colab_lock_acls"):
                    self._ka.relax_colab_lock_acls(cfg)

            # Auto-heal stale blocked_auth markers whenever live Colab ccu-info returns HTTP 200 OK
            if (
                isinstance(acct_info, dict)
                and not acct_info.get("balance_stale")
                and (acct_info.get("auth_status") == "ok" or acct_info.get("http_status") == 200)
            ):
                self._clear_stale_blocked_auth(pstate)

            now_ts = round(time.time(), 1)
            snap = {
                "sessions": sessions_list,
                "kernel_state": k_state,
                "kernel_detail": k_detail,
                "conns": conns,
                "account": acct_info,
                "error": sess_err,
                "updated_at": _now_iso(),
                "cached_at": now_ts,
                "synced": True,
                "from_cache": False,
            }
            with self._lock:
                self._runtime_cache[account_id] = snap
            if not sess_err:
                try:
                    _write_json(
                        ka_dir / "runtime_snapshot_cache.json",
                        {
                            "sessions": sessions_list,
                            "kernel_state": k_state,
                            "kernel_detail": k_detail,
                            "conns": conns,
                            "updated_at": snap["updated_at"],
                            "cached_at": now_ts,
                        },
                    )
                except OSError:
                    pass
            return snap
        finally:
            with self._lock:
                self._polling_ids.discard(account_id)

    def poll_all_once(self, *, force_account_refresh: bool = False) -> dict[str, dict[str, Any]]:
        self.ensure_migrated_from_keyring()
        profiles = self.list_profiles()
        if not profiles:
            return {}
        ids = [p["id"] for p in profiles if p.get("id")]
        with self._lock:
            self._polling_ids.update(ids)
        out: dict[str, dict[str, Any]] = {}
        try:
            with ThreadPoolExecutor(max_workers=min(8, max(1, len(ids)))) as pool:
                futs = {
                    pool.submit(self.poll_account_once, aid, force_account_refresh=force_account_refresh): aid
                    for aid in ids
                }
                for fut, aid in futs.items():
                    try:
                        out[aid] = fut.result()
                    except Exception:
                        pass
        finally:
            with self._lock:
                for aid in ids:
                    self._polling_ids.discard(aid)
        return out

    @staticmethod
    def _parse_deploy_progress(
        pstate: Path,
        ka_dir: Path,
        pipe_st: dict[str, Any],
    ) -> dict[str, Any]:
        """Extract live deployment step, percentage, elapsed time, and sub-step detail
        from pipeline_status.json, colab_provision.log, and state/deploy.log."""
        now_ts = time.time()
        started_at = 0.0
        try:
            started_at = float(pipe_st.get("deploy_started_at") or 0.0)
        except (TypeError, ValueError):
            started_at = 0.0
        if started_at <= 0.0:
            upd_raw = str(pipe_st.get("updated_at") or "").strip()
            if upd_raw:
                try:
                    started_at = datetime.fromisoformat(upd_raw).timestamp()
                except ValueError:
                    started_at = 0.0

        deploy_stage = str(pipe_st.get("deploy_stage") or "").strip()
        step_tag = "准备中"
        title = "准备部署环境与释放内核"
        detail = "正在初始化部署配置..."
        percent = 8
        last_line = ""

        # Check wrapper log for [1/4]..[4/4] if deploy_stage not set
        wrap_log = ka_dir / "colab_provision.log"
        if not deploy_stage and wrap_log.exists():
            try:
                wlines = wrap_log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
                for wl in reversed(wlines):
                    if "[4/4]" in wl:
                        deploy_stage = "sync"
                        break
                    if "[3/4]" in wl:
                        deploy_stage = "verify"
                        break
                    if "[2/4]" in wl:
                        deploy_stage = "run_script"
                        break
                    if "[1/4]" in wl:
                        deploy_stage = "upload"
                        break
            except OSError:
                pass

        if deploy_stage == "upload":
            step_tag, title, detail, percent = "1/4 上传", "上传部署脚本与密钥", "正在向 Colab 实例上传配置与隧道资产...", 14
        elif deploy_stage == "verify":
            step_tag, title, detail, percent = "3/4 核验", "核验公网入口与网关入池", "正在拉取 deploy_result.json 并探活网关节点...", 95
        elif deploy_stage == "sync":
            step_tag, title, detail, percent = "4/4 收尾", "同步客户端并启动保活", "正在同步本地配置并挂接持久保活流...", 98
        elif deploy_stage in ("", "run_script"):
            step_tag, title, detail, percent = "2/4 部署", "执行远程无头部署脚本", "正在连接 Colab 内核执行 deploy_qwen4.py...", 18
            dep_log = pstate / "deploy.log"
            try:
                dep_fresh = dep_log.exists() and (started_at <= 0.0 or dep_log.stat().st_mtime >= started_at - 15.0)
            except OSError:
                dep_fresh = False
            if dep_fresh:
                if started_at <= 0.0:
                    try:
                        started_at = dep_log.stat().st_ctime
                    except OSError:
                        pass
                try:
                    raw_bytes = dep_log.read_bytes()
                    if len(raw_bytes) > 65536:
                        raw_bytes = raw_bytes[-65536:]
                    text = raw_bytes.decode("utf-8", errors="replace")
                except OSError:
                    text = ""
                lines = [ln.strip() for ln in re.split(r"[\r\n]+", text) if ln.strip()]
                dl_file = ""
                dl_pct: Optional[int] = None
                dl_bytes_txt = ""
                for ln in lines:
                    if not ln.startswith("Warning:") and not ln.startswith("WARNING:"):
                        last_line = ln
                    if "=== [1/6]" in ln:
                        step_tag, title, detail, percent = "2/4 · 1/6", "探测实例硬件规格", "读取 GPU 显存、CPU 与磁盘信息...", 20
                    elif "=== [2/6]" in ln:
                        step_tag, title, detail, percent = "2/4 · 2/6", "计算防 KV 溢出推理参数", "按显存规划 Q8_0 / 768K / 3 槽位...", 24
                    elif "=== [3/6] Installing Basalt" in ln:
                        step_tag, title, detail, percent = "2/4 · 3/6", "部署 Basalt 原生引擎 (Blackwell)", "拉取预编译 Basalt 与服务端依赖 (约 10-20 秒)...", 34
                    elif "Basalt version:" in ln:
                        step_tag, title, detail, percent = "2/4 · 3/6", "Basalt 引擎就绪", ln[:90], 53
                    elif "=== [3/6]" in ln:
                        step_tag, title, detail, percent = "2/4 · 3/6", "编译 llama.cpp (CUDA)", "准备构建工具链 (首次约 1-2 分钟)...", 30
                    elif "apt-get" in ln and percent < 35:
                        step_tag, title, detail, percent = "2/4 · 3/6", "安装编译依赖", "安装 ninja-build / ccache / curl...", 33
                    elif "git clone" in ln and "llama.cpp" in ln:
                        step_tag, title, detail, percent = "2/4 · 3/6", "克隆 llama.cpp 源码", "拉取最新 llama.cpp 仓库...", 37
                    elif "cmake -S" in ln:
                        step_tag, title, detail, percent = "2/4 · 3/6", "配置 CMake CUDA 构建", "针对 Blackwell/Hopper 架构生成构建配置...", 41
                    elif "cmake --build" in ln:
                        step_tag, title, detail, percent = "2/4 · 3/6", "多核编译 llama-server", "正在并行编译 CUDA 推理引擎...", 47
                    elif "llama-server version:" in ln:
                        step_tag, title, detail, percent = "2/4 · 3/6", "llama-server 编译完成", ln[:90], 53
                    elif "=== [4/6]" in ln:
                        step_tag, title, detail, percent = "2/4 · 4/6", "下载模型权重 (HF)", "检查缓存并从 Hugging Face 拉取权重...", 56
                    elif ln.startswith("CACHED:"):
                        step_tag, title, detail, percent = "2/4 · 4/6", "复用已缓存权重", ln[:90], max(percent, 74)
                    elif ln.startswith("Downloading "):
                        fname = ln.split("/")[-1].replace(" ...", "").strip()
                        dl_file = fname
                        dl_pct = None
                        dl_bytes_txt = ""
                        if "mmproj" in fname.lower():
                            step_tag, title, detail, percent = "2/4 · 4/6", "下载 Vision 视觉权重", f"正在下载 {fname}...", max(percent, 78)
                        elif "mtp" in fname.lower():
                            step_tag, title, detail, percent = "2/4 · 4/6", "下载 MTP 加速权重", f"正在下载 {fname}...", max(percent, 81)
                        elif fname.lower().endswith(".basalt"):
                            step_tag, title, detail, percent = "2/4 · 4/6", "下载 Basalt 原生模型包", f"正在下载 {fname}...", max(percent, 58)
                        else:
                            step_tag, title, detail, percent = "2/4 · 4/6", "下载主模型权重 (约 59GB)", f"正在下载 {fname} (约需 2-3 分钟)...", max(percent, 58)
                    elif ln.startswith("OK: /content/models/"):
                        fname = ln.split("/")[-1]
                        step_tag, title, detail, percent = "2/4 · 4/6", "权重文件下载完成", f"已完成 {fname}", max(percent, 76)
                        dl_pct = None
                    elif "=== [5/6] Starting Basalt" in ln:
                        step_tag, title, detail, percent = "2/4 · 5/6", "启动 Basalt 原生推理服务", "正在加载 NVFP4/MXFP8 权重与 DFlash2 到显存...", 84
                        dl_file = ""
                    elif "Launching basalt" in ln:
                        step_tag, title, detail, percent = "2/4 · 5/6", "加载 Basalt 权重到显存 & 建隧道", "正在初始化 Blackwell Tensor Core 引擎与反向隧道...", 88
                    elif "=== [5/6]" in ln:
                        step_tag, title, detail, percent = "2/4 · 5/6", "启动 llama-server", "正在启动模型服务并加载权重到显存...", 84
                        dl_file = ""
                    elif "Launching llama-server" in ln:
                        step_tag, title, detail, percent = "2/4 · 5/6", "加载 81GB 权重到显存 & 建隧道", "正在加载 KV 池并建立网关反向隧道...", 88
                    elif "=== [6/6]" in ln:
                        step_tag, title, detail, percent = "2/4 · 6/6", "校验 OpenAI / Anthropic 接口", "执行双协议推理自检...", 92
                    elif "=== DEPLOY_RESULT_JSON_BEGIN ===" in ln:
                        step_tag, title, detail, percent = "2/4 · 完成", "远程部署完成", "正在回传硬件规格与接口信息...", 94
                    elif dl_file and percent < 84:
                        m_pct = re.search(r"(\d{1,3})%\|", ln)
                        m_sz = re.search(r"(\d+(?:\.\d+)?\s*[GMK]i?B\s*/\s*\d+(?:\.\d+)?\s*[GMK]i?B)", ln)
                        m_curl = re.search(r"downloading\s+\S+:\s+([0-9.]+\s*GiB\s*\([^)]+\))", ln)
                        if m_pct:
                            v = max(0, min(100, int(m_pct.group(1))))
                            if v > 0 or dl_pct is None:
                                dl_pct = v
                        if m_sz:
                            dl_bytes_txt = m_sz.group(1).replace(" ", "")
                        elif m_curl:
                            dl_bytes_txt = m_curl.group(1)
                if dl_file and percent < 84 and (dl_pct is not None or dl_bytes_txt):
                    if "mmproj" not in dl_file.lower() and "mtp" not in dl_file.lower() and dl_pct is not None:
                        percent = max(percent, min(75, 58 + int(dl_pct * 0.17)))
                    prog_bits = [f"{dl_pct}%" if dl_pct is not None else "", dl_bytes_txt]
                    prog_s = " · ".join(b for b in prog_bits if b)
                    if prog_s:
                        detail = f"{dl_file}: {prog_s}"

        elapsed_s = max(0, int(now_ts - started_at)) if started_at > 0.0 else 0
        return {
            "active": True,
            "step_tag": step_tag,
            "title": title,
            "detail": detail,
            "percent": max(5, min(99, int(percent))),
            "elapsed_s": elapsed_s,
            "last_line": last_line[:140],
        }

    @staticmethod
    def _clear_stale_blocked_auth(pstate: Path) -> bool:
        """Clear stale blocked_auth status/pipeline markers on disk once Colab auth is verified OK."""
        cleared = False
        st_p = pstate / "status.json"
        old_st = _read_json(st_p)
        if isinstance(old_st, dict) and old_st.get("state") == "blocked_auth":
            old_st["state"] = "idle"
            old_st["last_error"] = ""
            old_st["last_event"] = "鉴权已自动验证恢复，可重新启动抢占"
            old_st["consecutive_timeouts"] = 0
            try:
                _write_json(st_p, old_st)
                cleared = True
            except OSError:
                pass
        pipe_p = pstate / "pipeline_status.json"
        old_pipe = _read_json(pipe_p)
        if isinstance(old_pipe, dict) and old_pipe.get("phase") == "blocked_auth":
            old_pipe["phase"] = "idle"
            old_pipe["error"] = ""
            try:
                _write_json(pipe_p, old_pipe)
                cleared = True
            except OSError:
                pass
        return cleared

    @staticmethod
    def _clear_stale_cli_error(pstate: Path) -> bool:
        """Clear stale blocked_cli_error status/pipeline markers on disk once Colab CLI works or config is fixed."""
        cleared = False
        st_p = pstate / "status.json"
        old_st = _read_json(st_p)
        if isinstance(old_st, dict) and old_st.get("state") == "blocked_cli_error":
            old_st["state"] = "idle"
            old_st["last_error"] = ""
            old_st["last_event"] = "Colab CLI 已恢复可用，可重新启动抢占"
            try:
                _write_json(st_p, old_st)
                cleared = True
            except OSError:
                pass
        pipe_p = pstate / "pipeline_status.json"
        old_pipe = _read_json(pipe_p)
        if isinstance(old_pipe, dict):
            old_phase = str(old_pipe.get("phase") or "")
            old_err = str(old_pipe.get("error") or "")
            if old_phase == "blocked_cli_error" or (
                old_phase == "failed" and (cleared or "oserror launching colab cli" in old_err.lower())
            ):
                old_pipe["phase"] = "idle"
                old_pipe["error"] = ""
                try:
                    _write_json(pipe_p, old_pipe)
                    cleared = True
                except OSError:
                    pass
        return cleared

    @staticmethod
    def _clear_stale_session_limit(pstate: Path) -> bool:
        """Clear stale blocked_session_limit (HTTP 412) once no occupying session remains."""
        cleared = False
        st_p = pstate / "status.json"
        old_st = _read_json(st_p)
        if isinstance(old_st, dict) and old_st.get("state") == "blocked_session_limit":
            old_st["state"] = "idle"
            old_st["last_error"] = ""
            old_st["last_event"] = "占位实例已释放，可重新启动抢占"
            try:
                _write_json(st_p, old_st)
                cleared = True
            except OSError:
                pass
        pipe_p = pstate / "pipeline_status.json"
        old_pipe = _read_json(pipe_p)
        if isinstance(old_pipe, dict) and old_pipe.get("phase") == "blocked_session_limit":
            old_pipe["phase"] = "idle"
            old_pipe["error"] = ""
            try:
                _write_json(pipe_p, old_pipe)
                cleared = True
            except OSError:
                pass
        return cleared

    def clear_all_cli_errors(self) -> int:
        """Clear stale blocked_cli_error markers across all bound accounts (called after fixing colab_exe)."""
        cleared_cnt = 0
        for prof in self.list_profiles():
            aid = prof.get("id")
            if not aid:
                continue
            pdir = self.profile_dir(aid)
            if self._clear_stale_cli_error(pdir / "provisioner_state"):
                cleared_cnt += 1
            with self._lock:
                cur = self._runtime_cache.get(aid)
                if isinstance(cur, dict):
                    err_s = str(cur.get("error") or "")
                    if "colab cli" in err_s.lower():
                        cur["error"] = ""
        return cleared_cnt

    def _compute_account_workflow(
        self,
        *,
        gateway_enabled: bool,
        is_provisioning: bool,
        is_deploying: bool,
        deploy_progress: Optional[dict[str, Any]],
        phase: str,
        attempt: int,
        current_gpu: str,
        sessions: list[dict[str, str]],
        dep_res: dict[str, Any],
        in_gateway: bool,
        gw_node_id: str,
        ka_running: bool,
        ka_stop: bool,
        kernel_state: str,
        pstate: Path,
        ka_dir: Path,
        prov_state: str = "",
        auth_unauthorized: bool = False,
        prov_error: str = "",
    ) -> dict[str, Any]:
        has_sess = len(sessions) > 0
        brief_prov_err = " ".join(str(prov_error or "").split())[:140]
        # Stage 1: Provision GPU (once instance is online or deploying, Stage 1 is DONE!)
        if has_sess:
            s0 = sessions[0]
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "done", "detail": f"在线: {s0.get('hardware') or 'GPU'} ({s0.get('name') or 'session'})"}
        elif is_deploying:
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "done", "detail": "已分配 GPU，正在自动部署"}
        elif auth_unauthorized or prov_state == "blocked_auth" or phase == "blocked_auth":
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "error", "detail": "鉴权失效 (HTTP 401)，请点击「重授权」重新绑定并勾选全部权限"}
        elif is_provisioning:
            att_s = f"第 #{attempt} 轮" if attempt else "轮询中"
            gpu_s = f" ({current_gpu})" if current_gpu else ""
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "running", "detail": f"正在抢占 {att_s}{gpu_s}..."}
        elif prov_state == "blocked_cli_error" or phase == "blocked_cli_error":
            detail_cli = f"Colab CLI 无法启动：{brief_prov_err}" if brief_prov_err else "Colab CLI 无法启动，请检查设置中的 Colab CLI 路径"
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "error", "detail": detail_cli}
        elif prov_state == "blocked_session_limit" or phase == "blocked_session_limit":
            detail_412 = f"已有其他活跃实例占坑 (412)：{brief_prov_err}" if brief_prov_err else "已有其他活跃实例占用配额 (HTTP 412)，请先释放旧实例后再抢占"
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "error", "detail": detail_412}
        elif phase == "failed" or prov_state == "crashed":
            detail_fail = f"上次抢占异常退出：{brief_prov_err}" if brief_prov_err else "上次抢占异常退出"
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "error", "detail": detail_fail}
        else:
            s1 = {"id": "provision", "title": "1. 抢占 GPU 实例", "state": "idle", "detail": "待命（点「▶ 抢占」分配 GPU）"}

        # Stage 2: Deploy model
        if is_deploying:
            dp = deploy_progress or {}
            st_tag = dp.get("step_tag") or "部署中"
            st_title = dp.get("title") or "正在部署 llama-server..."
            st_det = dp.get("detail") or ""
            pct_val = dp.get("percent")
            s2_detail = f"[{st_tag}] {st_title}" + (f" · {st_det}" if st_det and st_det != st_title else "")
            s2 = {
                "id": "deploy",
                "title": "2. 无头编译与部署",
                "state": "running",
                "detail": s2_detail,
                "percent": pct_val,
                "elapsed_s": dp.get("elapsed_s", 0),
            }
        elif phase == "deploy_failed":
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "error", "detail": "部署失败，请查看部署日志"}
        elif has_sess and phase == "deploy_interrupted" and not in_gateway:
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "warn", "detail": "部署曾被中断（升级/重启），将自动重部署入池"}
        elif has_sess and (phase == "done" or dep_res or in_gateway):
            q = dep_res.get("quant") or "Q8_0"
            ctx = dep_res.get("ctx_size") or 0
            par = dep_res.get("parallel") or 0
            detail = f"{q} · {ctx // 1024}K · {par}槽" if ctx else "模型服务已就绪"
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "done", "detail": detail}
        elif has_sess:
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "warn", "detail": "实例在线，待部署模型"}
        else:
            s2 = {"id": "deploy", "title": "2. 无头编译与部署", "state": "idle", "detail": "抢占成功后自动触发"}

        # Stage 3: Gateway / Direct exposure
        if gateway_enabled:
            if in_gateway:
                s3 = {"id": "gateway", "title": "3. 接入网关负载均衡", "state": "done", "detail": f"已入池健康服务 ({gw_node_id})"}
            elif is_deploying:
                s3 = {"id": "gateway", "title": "3. 接入网关负载均衡", "state": "idle", "detail": "等待部署完成后自动建立反向隧道"}
            elif has_sess:
                s3 = {"id": "gateway", "title": "3. 接入网关负载均衡", "state": "warn", "detail": "实例在线但尚未在网关健康列表"}
            else:
                s3 = {"id": "gateway", "title": "3. 接入网关负载均衡", "state": "idle", "detail": "部署完成后自动注册入池"}
        else:
            cf_url = str(dep_res.get("cloudflare_url") or dep_res.get("public_url") or "").strip()
            if has_sess and cf_url:
                s3 = {"id": "gateway", "title": "3. 单机公网直连 (免VPS)", "state": "done", "detail": "Cloudflare 直连已就绪"}
            elif is_deploying:
                s3 = {"id": "gateway", "title": "3. 单机公网直连 (免VPS)", "state": "idle", "detail": "等待部署完成生成直连隧道"}
            elif has_sess:
                s3 = {"id": "gateway", "title": "3. 单机公网直连 (免VPS)", "state": "warn", "detail": "待部署生成公网直连地址"}
            else:
                s3 = {"id": "gateway", "title": "3. 单机公网直连 (免VPS)", "state": "idle", "detail": "单机直连模式，部署后直出 API"}

        # Stage 4: Keepalive
        if ka_stop:
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "warn", "detail": "已手动停止（守护暂停）"}
        elif ka_running and has_sess and kernel_state == "BUSY":
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "done", "detail": "内核 BUSY · 自动守护运行中"}
        elif ka_running:
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "running", "detail": "保活巡检运行中"}
        else:
            s4 = {"id": "keepalive", "title": "4. 持久保活与守护", "state": "idle", "detail": "保活未启动（部署后自动拉起）"}

        # Recommended log & live activity lines for THIS account
        rec_log = "keepalive"
        if is_deploying:
            rec_log = "deploy"
        elif is_provisioning:
            rec_log = "provisioner"
        elif not (ka_dir / "colab_keepalive.log").exists() and (pstate / "provisioner.log").exists():
            rec_log = "provisioner"

        log_res = self.get_account_logs(pstate.parent.name, rec_log, lines=22)
        if is_deploying:
            eff_phase = "deploying"
        elif is_provisioning:
            eff_phase = "provisioning"
        elif has_sess:
            eff_phase = "done" if (in_gateway or (not gateway_enabled and dep_res)) else (phase if phase in ("deploy_failed",) else "running")
        else:
            eff_phase = phase or "idle"
        return {
            "phase": eff_phase,
            "stages": [s1, s2, s3, s4],
            "recommended_log": rec_log,
            "activity_lines": log_res.get("lines") or [],
        }

    def get_accounts_snapshot(
        self,
        *,
        gateway_enabled: bool = True,
        gateway_nodes: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        profiles = self.list_profiles()
        expected = ("python", "qwen4console") if os.name == "nt" else None
        items: list[dict[str, Any]] = []
        with self._lock:
            cache_copy = copy.deepcopy(self._runtime_cache)
            polling_ids = set(self._polling_ids)

        gw_by_email: dict[str, dict[str, Any]] = {}
        for gn in gateway_nodes or []:
            if not isinstance(gn, dict):
                continue
            rt = gn.get("runtime") if isinstance(gn.get("runtime"), dict) else {}
            em = str(rt.get("account") or "").strip().lower()
            if em and (gn.get("healthy") or em not in gw_by_email):
                gw_by_email[em] = gn

        for meta in profiles:
            aid = meta["id"]
            pdir = self.profile_dir(aid)
            ka_dir = pdir / "keepalive"
            pstate = pdir / "provisioner_state"

            ka_pid = _read_pid_alive(ka_dir / "colab_keepalive.pid", self._ka, expected_names=expected)
            stream_pid = _read_pid_alive(ka_dir / "colab_stream.pid", self._ka)
            ka_stop = (ka_dir / "colab_keepalive.STOP").exists()

            prov_pid = _read_pid_alive(pstate / "provisioner.pid", self._ka, expected_names=expected)
            wrap_pid = _read_pid_alive(ka_dir / "colab_provision.pid", self._ka, expected_names=expected)
            prov_st = _read_json(pstate / "status.json") or {}
            pipe_st = _read_json(pstate / "pipeline_status.json") or {}
            dep_res = _read_json(pstate / "deploy_result.json") or {}

            rt_cache = cache_copy.get(aid) or {}
            acct_info = copy.deepcopy(rt_cache.get("account")) if isinstance(rt_cache.get("account"), dict) else None
            if not acct_info:
                acct_info = _read_json(ka_dir / "colab_account_cache.json") or {"email": meta.get("email", "")}
            if meta.get("email") and not acct_info.get("email"):
                acct_info["email"] = meta["email"]
            # Always keep missing_scopes synced with actual on-disk credentials.json
            if hasattr(self._ka, "inspect_credentials_file_scopes"):
                disk_missing = self._ka.inspect_credentials_file_scopes(pdir / "credentials.json")
                if disk_missing or "missing_scopes" not in acct_info:
                    acct_info["missing_scopes"] = list(disk_missing)

            email = str(meta.get("email") or acct_info.get("email") or aid).strip()
            sessions = rt_cache.get("sessions") or []
            k_state = rt_cache.get("kernel_state") or "LOADING"
            phase = str(pipe_st.get("phase") or "")
            if prov_pid and not phase:
                phase = "provisioning"
            deploy_pid_val = pipe_st.get("deploy_pid") or (pipe_st.get("pid") if phase == "deploying" else None)
            deploy_pid_alive = bool(
                isinstance(deploy_pid_val, int)
                and deploy_pid_val > 0
                and self._ka.pid_running(deploy_pid_val, expected_names=expected)
            )
            is_deploying = (phase == "deploying") and bool(wrap_pid or deploy_pid_alive)
            if phase == "deploying" and not is_deploying:
                # Grace window ONLY when no deploy_pid was recorded (synthetic tests / just-started stub)
                upd_s = str(pipe_st.get("updated_at") or "").strip()
                if upd_s and not deploy_pid_val:
                    is_deploying = True
                else:
                    # Dead deploy PID (e.g. interrupted by in-place upgrade or crash): never leave stale "deploying"!
                    phase = "deploy_interrupted"
            is_provisioning = bool(prov_pid) or (bool(wrap_pid) and not is_deploying and not sessions and phase in ("", "provisioning"))
            prov_running = bool(is_provisioning or is_deploying)
            deploy_progress = self._parse_deploy_progress(pstate, ka_dir, pipe_st) if is_deploying else None
            attempt_n = int(prov_st.get("attempt") or 0)
            cur_gpu = str(prov_st.get("current_gpu") or "")
            prov_state_str = str(prov_st.get("state") or "")
            prov_last_err = str(prov_st.get("last_error") or "")
            prov_last_outcome = str(prov_st.get("last_outcome") or "")
            try:
                consec_timeouts = int(prov_st.get("consecutive_timeouts") or 0)
            except (TypeError, ValueError):
                consec_timeouts = 0

            # If live ccu-info confirmed HTTP 200 / auth_status='ok' AFTER a previous blocked_auth
            # (e.g. a past proxy outage falsely flagged blocked_auth), auto-clear the stale lock!
            acct_auth_ok = bool(
                not acct_info.get("balance_stale")
                and (acct_info.get("auth_status") == "ok" or acct_info.get("http_status") == 200)
            )
            if acct_auth_ok and not is_provisioning and (prov_state_str == "blocked_auth" or phase == "blocked_auth"):
                acct_checked_ts = float(acct_info.get("checked_at") or acct_info.get("fetched_at") or 0.0)
                prov_updated_ts = _parse_iso_ts(prov_st.get("updated_at"))
                if prov_updated_ts <= 0.0:
                    try:
                        st_path = pstate / "status.json"
                        if st_path.exists():
                            prov_updated_ts = st_path.stat().st_mtime
                    except OSError:
                        prov_updated_ts = 0.0
                if acct_checked_ts <= 0.0 or prov_updated_ts <= 0.0 or acct_checked_ts >= (prov_updated_ts - 2.0):
                    self._clear_stale_blocked_auth(pstate)
                    if prov_state_str == "blocked_auth":
                        prov_state_str = "idle"
                        prov_last_err = ""
                    if phase == "blocked_auth":
                        phase = "idle"

            auth_unauth = bool(
                acct_info.get("auth_status") == "unauthorized"
                or acct_info.get("http_status") in (401, 403)
                or prov_state_str == "blocked_auth"
                or phase == "blocked_auth"
            )

            gw_node = gw_by_email.get(email.lower())
            in_gw = bool(gw_node and gw_node.get("healthy"))
            gw_nid = str(gw_node.get("id") or "") if gw_node else ""

            # Ignore stale deploy_result.json from a previous VM when a newer success.json exists
            dep_res_for_vm = dep_res
            if dep_res and not in_gw:
                succ_p = pstate / "success.json"
                dep_p = pstate / "deploy_result.json"
                try:
                    if succ_p.exists() and dep_p.exists() and (succ_p.stat().st_mtime > dep_p.stat().st_mtime + 10.0):
                        dep_res_for_vm = {}
                except OSError:
                    pass

            wf = self._compute_account_workflow(
                gateway_enabled=gateway_enabled,
                is_provisioning=is_provisioning,
                is_deploying=is_deploying,
                deploy_progress=deploy_progress,
                phase=phase,
                attempt=attempt_n,
                current_gpu=cur_gpu,
                sessions=sessions,
                dep_res=dep_res_for_vm,
                in_gateway=in_gw,
                gw_node_id=gw_nid,
                ka_running=bool(ka_pid),
                ka_stop=ka_stop,
                kernel_state=k_state,
                pstate=pstate,
                ka_dir=ka_dir,
                prov_state=prov_state_str,
                auth_unauthorized=auth_unauth,
                prov_error=prov_last_err or str(pipe_st.get("error") or ""),
            )

            items.append(
                {
                    "id": aid,
                    "email": email,
                    "label": meta.get("label") or "",
                    "gpus": meta.get("gpus") or "",
                    "proxy": meta.get("proxy") or "",
                    "enabled": bool(meta.get("enabled", True)),
                    "created_at": meta.get("created_at") or "",
                    "account": acct_info,
                    "sessions": sessions,
                    "kernel_state": k_state,
                    "kernel_detail": rt_cache.get("kernel_detail") or "",
                    "conns": rt_cache.get("conns"),
                    "error": rt_cache.get("error") or "",
                    "updated_at": rt_cache.get("updated_at") or "",
                    "synced": bool(rt_cache.get("synced", False)),
                    "syncing": bool((aid in polling_ids) or not rt_cache.get("synced", False)),
                    "from_cache": bool(rt_cache.get("from_cache", False)),
                    "gateway_healthy": in_gw,
                    "gateway_node_id": gw_nid,
                    "workflow": wf,
                    "provision": {
                        "running": prov_running,
                        "provisioning": is_provisioning,
                        "pid": prov_pid,
                        "wrapper_pid": wrap_pid,
                        "phase": wf["phase"],
                        "attempt": attempt_n,
                        "current_gpu": cur_gpu,
                        "state": prov_state_str,
                        "last_outcome": prov_last_outcome,
                        "consecutive_timeouts": consec_timeouts,
                        "last_error": prov_last_err[:320],
                        "last_event": self._pv._format_log_line(str(prov_st.get("last_event") or "")),
                    },
                    "keepalive": {
                        "running": bool(ka_pid),
                        "pid": ka_pid,
                        "stream_running": bool(stream_pid),
                        "stream_pid": stream_pid,
                        "manual_stopped": ka_stop,
                    },
                    "deploy": {
                        "deploying": is_deploying,
                        "deployed": bool(dep_res_for_vm),
                        "engine": dep_res_for_vm.get("engine", ""),
                        "drafter": dep_res_for_vm.get("drafter", ""),
                        "phase": phase,
                        "error": str(pipe_st.get("error") or ""),
                        "progress": deploy_progress,
                        "quant": dep_res_for_vm.get("quant", ""),
                        "ctx_size": dep_res_for_vm.get("ctx_size", 0),
                        "parallel": dep_res_for_vm.get("parallel", 0),
                        "cloudflare_url": dep_res_for_vm.get("cloudflare_url", ""),
                        "claimed_port": str(dep_res_for_vm.get("claimed_remote_port") or pipe_st.get("claimed_port") or ""),
                    },
                }
            )
        return items

    def get_account_logs(self, account_id: str, source: str, lines: int = 120) -> dict[str, Any]:
        pdir = self.profile_dir(account_id)
        if not pdir.exists():
            return {"source": source, "account_id": account_id, "label": source, "path": "", "exists": False, "updated_at": "", "lines": []}
        ka_dir = pdir / "keepalive"
        pstate = pdir / "provisioner_state"
        n = max(10, min(int(lines or 120), 600))
        pv_log = pstate / ("provisioner.log" if (pstate / "provisioner.log").exists() else "provisioner.out.log")
        mapping: dict[str, tuple[Path, bool, str]] = {
            "keepalive": (ka_dir / "colab_keepalive.log", False, "保活心跳日志 (colab_keepalive.log)"),
            "stream": (ka_dir / "colab_stream.log", False, "保活流错误日志 (colab_stream.log)"),
            "pipeline": (ka_dir / "colab_provision.log", False, "流水线调度日志 (colab_provision.log)"),
            "provisioner": (pv_log, True, "抢占引擎日志 (provisioner.log)"),
            "deploy": (pstate / "deploy.log", False, "模型无头部署日志 (deploy.log)"),
        }
        path, fmt_pv, label = mapping.get(source, mapping["provisioner"])
        tail_lines: list[str] = []
        mtime = ""
        if path.exists():
            try:
                raw = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
                tail_lines = [self._pv._format_log_line(l) for l in raw] if fmt_pv else raw
                mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            except OSError:
                tail_lines = []
        return {
            "source": source,
            "account_id": account_id,
            "label": label,
            "path": str(path),
            "exists": path.exists(),
            "updated_at": mtime,
            "lines": tail_lines,
        }

    def collect_upgrade_resume_state(self) -> list[dict[str, Any]]:
        """Capture running keepalive / provision / deploy flags across all profiles before silent upgrade."""
        entries: list[dict[str, Any]] = []
        for item in self.get_accounts_snapshot():
            ka_on = bool(item["keepalive"]["running"] and not item["keepalive"]["manual_stopped"])
            dep_on = bool(item["deploy"]["deploying"])
            pv_on = bool(item["provision"]["provisioning"]) and not dep_on
            if ka_on or pv_on or dep_on:
                entries.append({"id": item["id"], "keepalive": ka_on, "provision": pv_on, "deploy": dep_on})
        return entries

    def resume_after_upgrade(self, entries: list[dict[str, Any]]) -> None:
        for ent in entries or []:
            if not isinstance(ent, dict):
                continue
            aid = str(ent.get("id") or "").strip()
            if not aid or not self.get_profile(aid):
                continue
            if ent.get("deploy"):
                # Resume interrupted model deployment directly (deploy_now auto-starts keepalive on finish)
                try:
                    self.run_account_action(aid, "deploy_now")
                except Exception:
                    pass
                continue
            if ent.get("keepalive"):
                try:
                    self.run_account_action(aid, "keepalive_start")
                except Exception:
                    pass
            if ent.get("provision"):
                try:
                    self.run_account_action(aid, "provision_start")
                except Exception:
                    pass
