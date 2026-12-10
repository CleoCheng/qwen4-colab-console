#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified code vs. user-data path resolver supporting both source checkout and
PyInstaller installed/portable Windows builds.

Key upgrade guarantee:
- In source/dev mode, all paths point to the existing project directory (100%
  backward-compatible with existing scripts and batch wrappers).
- In installed (PyInstaller frozen) mode, immutable application code lives in
  the installation directory while ALL mutable user data (`colab_config.json`,
  `keys/`, `state/`, logs, PID/STOP markers) lives in `%LOCALAPPDATA%\\Qwen4Console`
  (or `./data` if `portable.flag` sits beside the executable), so upgrading via
  the Windows installer NEVER overwrites user configs, API keys, or SSH keys.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

from app.version import APP_SLUG, DEFAULT_UPDATE_REPO


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def executable_dir() -> Path:
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def bundle_root() -> Path:
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return executable_dir()
    return Path(__file__).resolve().parent.parent


def ui_dir() -> Path:
    return bundle_root() / "app" / "ui"


def data_root() -> Path:
    env_dir = (os.environ.get("QWEN4_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if is_frozen():
        exe_dir = executable_dir()
        if (exe_dir / "portable.flag").exists():
            return exe_dir / "data"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / APP_SLUG
        if os.name == "nt":
            local_app = os.environ.get("LOCALAPPDATA")
            if local_app:
                return Path(local_app) / APP_SLUG
            return Path.home() / f".{APP_SLUG.lower()}"
        xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
        if xdg:
            return Path(xdg).expanduser() / APP_SLUG
        return Path.home() / ".local" / "share" / APP_SLUG
    return bundle_root()


def keepalive_dir() -> Path:
    root = data_root()
    if not is_frozen():
        legacy = root / "Qwen4保活"
        if legacy.exists():
            return legacy
        alt = root / "keepalive"
        if alt.exists():
            return alt
        return legacy
    return root / "keepalive"


def provisioner_dir() -> Path:
    root = data_root()
    if not is_frozen():
        return root / "colab-gpu-provisioner"
    return root / "provisioner"


def app_profile_dir() -> Path:
    return data_root() / ".app_profile"


def accounts_dir() -> Path:
    return data_root() / "accounts"


def default_starter_config(prov_dir: Path) -> dict:
    return {
        "_说明": "Qwen4 GPU 算力控制台配置（保存即生效）。支持「单机直连模式（免 VPS）」与「多节点负载均衡网关模式」自由切换。",
        "session": "",
        "colab_exe": "",
        "colab_auth": "oauth2",
        "provisioner_dir": str(prov_dir),
        "gateway_enabled": False,
        "sg_fixed_url": "",
        "sg_openai_base_url": "",
        "sg_tunnel_host": "",
        "sg_tunnel_user": "colabtun",
        "sg_tunnel_port": 18080,
        "sg_tunnel_port_pool": "18100-18199",
        "local_port": 18080,
        "api_key": "",
        "model": "Qwen4-35B-A3B-Uncensored",
        "colab_proxy": "auto",
        "vps_proxy_url": "",
        "min_interval": 300,
        "max_interval": 480,
        "idle_restart_rounds": 3,
        "update_repo": DEFAULT_UPDATE_REPO,
        "provision": {
            "gpus": "G4, H100",
            "gpu_rounds": {"G4": 1, "H100": 0},
            "session_prefix": "auto",
            "min_timeout": 120,
            "max_timeout": 180,
            "max_attempts": 0,
            "high_mem": False,
            "auth": "oauth2",
            "auto_deploy": True,
            "auto_keepalive": True,
            "sync_ccswitch": True,
        },
        "deploy": {
            "kv_type": "q8_0",
            "ctx_size": 0,
            "ctx_per_slot": 262144,
            "parallel": 3,
            "safe_kv_pool": True,
            "codex_auto_compact_limit": 131072,
        },
    }


def ensure_user_data_seeded() -> None:
    """Ensure mutable user data directories and starter config exist in frozen builds,
    and keep bundled deployment scripts synchronized without touching user secrets."""
    if not is_frozen():
        return
    ka_dir = keepalive_dir()
    pv_dir = provisioner_dir()
    ka_dir.mkdir(parents=True, exist_ok=True)
    (pv_dir / "keys").mkdir(parents=True, exist_ok=True)
    (pv_dir / "state").mkdir(parents=True, exist_ok=True)

    # Refresh immutable deployment scripts from bundle into user provisioner dir
    # Always normalize `.sh` files to Unix LF so Linux bash on Colab never fails with exit status 2.
    src_pv = bundle_root() / "colab-gpu-provisioner"
    for fname in ("colab_provisioner.py", "deploy_qwen4.py", "start_sg_tunnel.sh", "sync_ccswitch.py"):
        src = src_pv / fname
        if src.is_file():
            dst = pv_dir / fname
            try:
                if fname.endswith(".sh"):
                    raw = src.read_bytes().replace(b"\r\n", b"\n")
                    dst.write_bytes(raw)
                else:
                    shutil.copy2(src, dst)
            except OSError:
                pass

    cfg_path = ka_dir / "colab_config.json"
    if not cfg_path.exists():
        cfg_path.write_text(
            json.dumps(default_starter_config(pv_dir), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
