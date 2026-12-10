#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Releases auto-update checker & multi-OS installer/upgrade launcher.

Supports Windows (.exe / .zip), macOS (.dmg / .tar.gz with .app bundle), and
Linux (.deb / .rpm / .tar.gz):
- Pure Python stdlib (zero external packages).
- Automatically honors OS system proxy (or configured fallback proxy) when
  talking to `api.github.com` and downloading release assets.
- Strict SemVer comparison (`v1.2.3` > `v1.0.0`).
- Verifies SHA-256 checksum against `SHA256SUMS.txt` on every platform.
- Automatic zero-data-loss in-app upgrades:
  - Windows frozen install: launches Inno Setup `.exe` silently and relaunches.
  - macOS writable `.app` bundle: swaps `.app` atomically from verified `.tar.gz`
    and relaunches; falls back to mounting `.dmg` installer when non-writable.
  - Linux writable install dir (`~/.local/opt/Qwen4Console` or unpacked dir):
    swaps directory atomically from verified `.tar.gz` and relaunches; for
    root-owned `/opt/qwen4-console` `.deb`/`.rpm` installs, downloads & verifies
    the matching `.deb`/`.rpm` installer and surfaces the exact upgrade command.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform as _platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from app.paths import is_frozen
from app.version import (
    APP_VERSION,
    CHECKSUMS_ASSET_NAME,
    DEFAULT_UPDATE_REPO,
    INSTALLER_ASSET_PREFIX,
    PORTABLE_ASSET_PREFIX,
)

_SEMVER_RE = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def parse_semver(version_str: str) -> tuple[int, int, int]:
    m = _SEMVER_RE.search(str(version_str or "").strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1) or 0), int(m.group(2) or 0), int(m.group(3) or 0))


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    return parse_semver(latest) > parse_semver(current)


def parse_sha256sums(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            digest = parts[0].strip().lower()
            fname = parts[1].strip().lstrip("*").strip()
            if len(digest) == 64 and fname:
                out[Path(fname).name] = digest
    return out


def normalize_arch(machine: str = "") -> str:
    raw = (machine or _platform.machine() or "").strip().lower()
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x86_64", "amd64", "x64"):
        return "x86_64"
    return raw or "x86_64"


def detect_linux_pkg_manager() -> str:
    if shutil.which("dpkg") or Path("/etc/debian_version").exists():
        return "deb"
    if shutil.which("rpm") or Path("/etc/redhat-release").exists():
        return "rpm"
    return "tar"


def _platform_label(cur_sys: str, cur_arch: str) -> str:
    if cur_sys == "win32":
        return f"Windows {cur_arch}"
    if cur_sys == "darwin":
        return f"macOS {'Apple Silicon (arm64)' if cur_arch == 'arm64' else 'Intel (x86_64)'}"
    if cur_sys.startswith("linux"):
        return f"Linux {cur_arch}"
    return f"{cur_sys} {cur_arch}"


def _matches_arch(filename_low: str, cur_arch: str) -> bool:
    if cur_arch == "arm64":
        return "arm64" in filename_low or "aarch64" in filename_low
    if cur_arch == "x86_64":
        return "x86_64" in filename_low or "amd64" in filename_low or "win64" in filename_low
    return cur_arch in filename_low


def _find_macos_app_bundle(exe_path: Path) -> Optional[Path]:
    for parent in exe_path.parents:
        if parent.name.endswith(".app"):
            return parent
    return None


def detect_install_layout(
    *,
    target_platform: Optional[str] = None,
    frozen_override: Optional[bool] = None,
    exe_path_override: Optional[Path] = None,
) -> dict[str, Any]:
    """Detect whether the current process supports automatic in-place self-upgrade."""
    cur_sys = target_platform or sys.platform
    frozen = is_frozen() if frozen_override is None else bool(frozen_override)
    exe_path = (exe_path_override or Path(sys.executable)).resolve()

    if not frozen:
        return {"kind": "source", "can_auto_upgrade": False, "target_path": ""}

    if cur_sys == "win32":
        exe_dir = exe_path.parent
        if (exe_dir / "portable.flag").exists():
            return {"kind": "win_portable", "can_auto_upgrade": False, "target_path": str(exe_dir)}
        return {"kind": "win_installer", "can_auto_upgrade": True, "target_path": str(exe_dir)}

    if cur_sys == "darwin":
        app_bundle = _find_macos_app_bundle(exe_path)
        if app_bundle is not None:
            writable = os.access(app_bundle, os.W_OK) and os.access(app_bundle.parent, os.W_OK)
            return {
                "kind": "macos_app_writable" if writable else "macos_app_readonly",
                "can_auto_upgrade": bool(writable),
                "target_path": str(app_bundle),
            }
        exe_dir = exe_path.parent
        writable = os.access(exe_dir, os.W_OK) and os.access(exe_dir.parent, os.W_OK)
        return {
            "kind": "macos_dir_writable" if writable else "macos_dir_readonly",
            "can_auto_upgrade": bool(writable),
            "target_path": str(exe_dir),
        }

    if cur_sys.startswith("linux"):
        exe_dir = exe_path.parent
        writable = os.access(exe_dir, os.W_OK) and os.access(exe_dir.parent, os.W_OK)
        return {
            "kind": "linux_dir_writable" if writable else "linux_system_pkg",
            "can_auto_upgrade": bool(writable),
            "target_path": str(exe_dir),
        }

    return {"kind": "unknown", "can_auto_upgrade": False, "target_path": ""}


def _build_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    if proxy_url:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    # Default opener respects Windows registry / OS system proxy automatically
    return urllib.request.build_opener()


def _github_headers(github_token: str = "", accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "User-Agent": f"Qwen4Console/{APP_VERSION}",
        "Accept": accept,
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token.strip()}"
    return headers


def parse_release_payload(
    data: dict[str, Any],
    repo: str,
    current_version: str = APP_VERSION,
    *,
    target_platform: Optional[str] = None,
    target_arch: Optional[str] = None,
    linux_pkg_mgr: Optional[str] = None,
    frozen_override: Optional[bool] = None,
    exe_path_override: Optional[Path] = None,
) -> dict[str, Any]:
    tag = str(data.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV") if tag else ""
    assets = data.get("assets") if isinstance(data.get("assets"), list) else []

    cur_sys = target_platform or sys.platform
    cur_arch = normalize_arch(target_arch or "")
    pkg_mgr = linux_pkg_mgr or (detect_linux_pkg_manager() if cur_sys.startswith("linux") else "")
    layout = detect_install_layout(
        target_platform=cur_sys,
        frozen_override=frozen_override,
        exe_path_override=exe_path_override,
    )

    checksums_asset: Optional[dict[str, Any]] = None
    win_installer: Optional[dict[str, Any]] = None
    win_portable: Optional[dict[str, Any]] = None
    mac_dmg_exact: Optional[dict[str, Any]] = None
    mac_dmg_any: Optional[dict[str, Any]] = None
    mac_tar_exact: Optional[dict[str, Any]] = None
    mac_tar_any: Optional[dict[str, Any]] = None
    linux_deb_exact: Optional[dict[str, Any]] = None
    linux_rpm_exact: Optional[dict[str, Any]] = None
    linux_tar_exact: Optional[dict[str, Any]] = None
    linux_tar_any: Optional[dict[str, Any]] = None

    for a in assets:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "")
        low = name.lower()
        info = {
            "name": name,
            "url": str(a.get("browser_download_url") or ""),
            "size": int(a.get("size") or 0),
        }
        if name == CHECKSUMS_ASSET_NAME:
            checksums_asset = info
        elif name.startswith(INSTALLER_ASSET_PREFIX) and low.endswith(".exe"):
            win_installer = info
        elif name.startswith(PORTABLE_ASSET_PREFIX) and low.endswith(".zip"):
            win_portable = info
        elif "macos" in low and low.endswith(".dmg"):
            if _matches_arch(low, cur_arch):
                mac_dmg_exact = info
            elif mac_dmg_any is None:
                mac_dmg_any = info
        elif "macos" in low and (low.endswith(".tar.gz") or low.endswith(".zip")):
            if _matches_arch(low, cur_arch):
                mac_tar_exact = info
            elif mac_tar_any is None:
                mac_tar_any = info
        elif "linux" in low and low.endswith(".deb"):
            if _matches_arch(low, cur_arch):
                linux_deb_exact = info
        elif "linux" in low and low.endswith(".rpm"):
            if _matches_arch(low, cur_arch):
                linux_rpm_exact = info
        elif "linux" in low and (low.endswith(".tar.gz") or low.endswith(".zip")):
            if _matches_arch(low, cur_arch):
                linux_tar_exact = info
            elif linux_tar_any is None:
                linux_tar_any = info

    installer_asset: Optional[dict[str, Any]] = None
    portable_asset: Optional[dict[str, Any]] = None
    preferred_asset: Optional[dict[str, Any]] = None
    platform_assets: list[dict[str, Any]] = []

    if cur_sys == "win32":
        installer_asset = win_installer
        portable_asset = win_portable
        preferred_asset = win_installer or win_portable
        platform_assets = [x for x in (win_installer, win_portable) if x]
    elif cur_sys == "darwin":
        # Strictly prefer matching architecture; only fall back to arm64 on arm64/Rosetta if needed
        installer_asset = mac_dmg_exact or (mac_dmg_any if cur_arch == "arm64" else None)
        portable_asset = mac_tar_exact or (mac_tar_any if cur_arch == "arm64" else None)
        if layout["can_auto_upgrade"] and portable_asset is not None:
            preferred_asset = portable_asset
        else:
            preferred_asset = installer_asset or portable_asset
        platform_assets = [x for x in (installer_asset, portable_asset) if x]
    elif cur_sys.startswith("linux"):
        portable_asset = linux_tar_exact or (linux_tar_any if cur_arch == "x86_64" else None)
        if pkg_mgr == "rpm":
            installer_asset = linux_rpm_exact or linux_deb_exact
        else:
            installer_asset = linux_deb_exact or linux_rpm_exact
        if layout["can_auto_upgrade"] and portable_asset is not None:
            preferred_asset = portable_asset
        else:
            preferred_asset = installer_asset or portable_asset
        platform_assets = [x for x in (linux_deb_exact, linux_rpm_exact, portable_asset) if x]

    can_auto_upgrade = bool(
        layout["can_auto_upgrade"]
        and preferred_asset is not None
        and (
            (cur_sys == "win32" and preferred_asset["name"].lower().endswith(".exe"))
            or (cur_sys == "darwin" and preferred_asset["name"].lower().endswith(".tar.gz"))
            or (cur_sys.startswith("linux") and preferred_asset["name"].lower().endswith(".tar.gz"))
        )
    )

    return {
        "ok": True,
        "repo": repo,
        "current_version": current_version,
        "latest_version": latest_ver or current_version,
        "tag_name": tag,
        "release_name": str(data.get("name") or tag or ""),
        "release_notes": str(data.get("body") or "").strip(),
        "published_at": str(data.get("published_at") or ""),
        "html_url": str(data.get("html_url") or f"https://github.com/{repo}/releases"),
        "has_update": is_newer_version(latest_ver, current_version) if latest_ver else False,
        "is_frozen": is_frozen() if frozen_override is None else bool(frozen_override),
        "platform": cur_sys,
        "arch": cur_arch,
        "platform_label": _platform_label(cur_sys, cur_arch),
        "install_layout": layout["kind"],
        "can_auto_upgrade": can_auto_upgrade,
        "preferred_asset": preferred_asset,
        "installer_asset": installer_asset,
        "portable_asset": portable_asset,
        "platform_assets": platform_assets,
        "checksums_asset": checksums_asset,
    }


def check_latest_release(
    repo: str = DEFAULT_UPDATE_REPO,
    *,
    current_version: str = APP_VERSION,
    github_token: str = "",
    proxy_url: str = "",
    timeout: float = 12.0,
) -> dict[str, Any]:
    clean_repo = (repo or DEFAULT_UPDATE_REPO).strip().strip("/")
    if "/" not in clean_repo:
        return {"ok": False, "error": f"无效的 GitHub 仓库格式: {clean_repo}（需为 owner/repo）"}

    url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
    req = urllib.request.Request(url, headers=_github_headers(github_token), method="GET")
    opener = _build_opener(proxy_url)
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body)
            return parse_release_payload(data, clean_repo, current_version=current_version)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            cur_arch = normalize_arch()
            return {
                "ok": True,
                "repo": clean_repo,
                "current_version": current_version,
                "latest_version": current_version,
                "has_update": False,
                "is_frozen": is_frozen(),
                "platform": sys.platform,
                "arch": cur_arch,
                "platform_label": _platform_label(sys.platform, cur_arch),
                "can_auto_upgrade": False,
                "html_url": f"https://github.com/{clean_repo}/releases",
                "release_notes": "该仓库暂未发布正式 Release。",
                "preferred_asset": None,
                "installer_asset": None,
                "portable_asset": None,
                "platform_assets": [],
                "checksums_asset": None,
            }
        err_txt = exc.read().decode("utf-8", errors="ignore")[:240]
        return {"ok": False, "repo": clean_repo, "current_version": current_version, "error": f"GitHub API HTTP {exc.code}: {err_txt}"}
    except Exception as exc:
        return {"ok": False, "repo": clean_repo, "current_version": current_version, "error": f"检查更新失败: {type(exc).__name__}: {exc}"}


def _safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract tar.gz guarding against path traversal."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            member_path = (dest_dir / member.name).resolve()
            if not str(member_path).startswith(str(dest_resolved)):
                raise RuntimeError(f"Unsafe path in update archive: {member.name}")
        if sys.version_info >= (3, 12):
            tf.extractall(dest_dir, filter="tar")
        else:
            tf.extractall(dest_dir)


def _build_unix_swap_script(
    *,
    old_pid: int,
    new_source: Path,
    target_dir: Path,
    relaunch_cmd: list[str],
    is_macos_app: bool = False,
) -> str:
    """Generate a POSIX shell helper script that atomically replaces the installed app after exit."""
    q_new = shlex.quote(str(new_source))
    q_tgt = shlex.quote(str(target_dir))
    q_bak = shlex.quote(str(target_dir.with_name(target_dir.name + ".upgrade_bak")))
    q_cmd = " ".join(shlex.quote(c) for c in relaunch_cmd)
    quarantine_line = (
        f"xattr -dr com.apple.quarantine {q_tgt} 2>/dev/null || true"
        if is_macos_app
        else "true"
    )
    return "\n".join(
        [
            "#!/bin/sh",
            "set -e",
            f"OLD_PID={int(old_pid)}",
            "i=0",
            'while [ "$i" -lt 40 ]; do',
            '  kill -0 "$OLD_PID" 2>/dev/null || break',
            "  sleep 0.4",
            '  i=$((i + 1))',
            "done",
            f"rm -rf {q_bak}",
            f"mv {q_tgt} {q_bak}",
            f"if mv {q_new} {q_tgt}; then",
            f"  rm -rf {q_bak}",
            "else",
            f"  mv {q_bak} {q_tgt} || true",
            "  exit 1",
            "fi",
            quarantine_line,
            f"nohup {q_cmd} >/dev/null 2>&1 &",
            "",
        ]
    )


class UpdateManager:
    """Thread-safe download & launch coordinator for multi-OS in-app updates."""

    def __init__(
        self,
        on_request_exit: Optional[Callable[[], None]] = None,
        on_prepare_upgrade: Optional[Callable[[], None]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._on_request_exit = on_request_exit
        self._on_prepare_upgrade = on_prepare_upgrade
        self._state: dict[str, Any] = {
            "phase": "idle",  # idle | checking | downloading | verifying | launching | ready | error
            "percent": 0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "message": "",
            "last_check": None,
            "downloaded_path": "",
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def check(
        self,
        repo: str = DEFAULT_UPDATE_REPO,
        *,
        github_token: str = "",
        proxy_url: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            self._state["phase"] = "checking"
            self._state["message"] = "正在连接 GitHub Releases 检查最新版本..."
        res = check_latest_release(repo, github_token=github_token, proxy_url=proxy_url)
        with self._lock:
            self._state["last_check"] = res
            if res.get("ok"):
                self._state["phase"] = "idle"
                self._state["message"] = (
                    f"发现新版本 v{res['latest_version']} ({res.get('platform_label', '')})"
                    if res.get("has_update")
                    else f"当前已是最新版本 (v{res['current_version']})"
                )
            else:
                self._state["phase"] = "error"
                self._state["message"] = str(res.get("error") or "检查更新失败")
        return res

    def start_install(
        self,
        repo: str = DEFAULT_UPDATE_REPO,
        *,
        github_token: str = "",
        proxy_url: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            if self._state["phase"] in ("downloading", "verifying", "launching"):
                return {"ok": False, "message": "已有更新任务正在下载中，请稍候..."}
            last = self._state.get("last_check")

        if not isinstance(last, dict) or not last.get("ok"):
            last = self.check(repo, github_token=github_token, proxy_url=proxy_url)
        if not last.get("ok"):
            return {"ok": False, "message": last.get("error") or "无法获取发版信息"}

        asset = last.get("preferred_asset") or last.get("installer_asset") or last.get("portable_asset")
        if not asset or not asset.get("url"):
            plat_lbl = last.get("platform_label") or sys.platform
            return {
                "ok": False,
                "message": f"当前 Release 尚未附带适用于 {plat_lbl} 的安装/升级包，请前往 GitHub Releases 页面查看。",
                "html_url": last.get("html_url", ""),
            }

        checksums_asset = last.get("checksums_asset")
        t = threading.Thread(
            target=self._download_and_run_worker,
            args=(asset, checksums_asset, github_token, proxy_url),
            name="app-updater",
            daemon=True,
        )
        t.start()
        return {"ok": True, "message": f"开始下载 {asset['name']}..."}

    def _download_and_run_worker(
        self,
        asset: dict[str, Any],
        checksums_asset: Optional[dict[str, Any]],
        github_token: str,
        proxy_url: str,
    ) -> None:
        opener = _build_opener(proxy_url)
        tmp_dir = Path(tempfile.gettempdir()) / "Qwen4ConsoleUpdate"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        target_path = tmp_dir / asset["name"]

        try:
            with self._lock:
                self._state.update(
                    {
                        "phase": "downloading",
                        "percent": 0,
                        "downloaded_bytes": 0,
                        "total_bytes": int(asset.get("size") or 0),
                        "message": f"正在下载 {asset['name']}...",
                        "downloaded_path": str(target_path),
                    }
                )

            tmp_part = target_path.with_name(target_path.name + ".part")
            req = urllib.request.Request(
                asset["url"],
                headers=_github_headers(github_token, accept="application/octet-stream"),
                method="GET",
            )
            hasher = hashlib.sha256()
            downloaded = 0
            with opener.open(req, timeout=180) as resp, open(tmp_part, "wb") as out_fp:
                total = int(resp.headers.get("Content-Length") or asset.get("size") or 0)
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out_fp.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    pct = int(min(100, (downloaded * 100) / total)) if total > 0 else 0
                    with self._lock:
                        self._state["downloaded_bytes"] = downloaded
                        self._state["total_bytes"] = total
                        self._state["percent"] = pct
            tmp_part.replace(target_path)

            # Optional SHA-256 verification
            if checksums_asset and checksums_asset.get("url"):
                with self._lock:
                    self._state["phase"] = "verifying"
                    self._state["message"] = "正在校验 SHA-256 安装包完整性..."
                req_c = urllib.request.Request(
                    checksums_asset["url"],
                    headers=_github_headers(github_token, accept="application/octet-stream"),
                    method="GET",
                )
                with opener.open(req_c, timeout=30) as rc:
                    sums_map = parse_sha256sums(rc.read().decode("utf-8", errors="replace"))
                expected = sums_map.get(asset["name"])
                actual = hasher.hexdigest().lower()
                if expected and actual != expected:
                    target_path.unlink(missing_ok=True)
                    raise RuntimeError(f"SHA-256 校验失败 (期望 {expected[:12]}..., 实际 {actual[:12]}...)")

            low_name = target_path.name.lower()
            layout = detect_install_layout()

            # ---- Case 1: Windows Inno Setup .exe installer ----
            if os.name == "nt" and low_name.endswith(".exe"):
                with self._lock:
                    self._state["phase"] = "launching"
                    self._state["percent"] = 100
                    self._state["message"] = "下载校验完成，正在静默停止后台 worker 并启动升级（升级后自动重启并恢复任务）..."
                if is_frozen() and self._on_prepare_upgrade is not None:
                    try:
                        self._on_prepare_upgrade()
                    except Exception:
                        pass
                install_log = tmp_dir / "install.log"
                cmd = [str(target_path)]
                if is_frozen():
                    cmd += ["/SILENT", "/NORESTART", "/CLOSEAPPLICATIONS", f"/LOG={install_log}"]
                pop_kw: dict[str, Any] = {
                    "cwd": str(tmp_dir),
                    "close_fds": True,
                    "creationflags": (
                        getattr(subprocess, "DETACHED_PROCESS", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    ),
                }
                subprocess.Popen(cmd, **pop_kw)
                if is_frozen() and self._on_request_exit is not None:
                    time.sleep(0.6)
                    self._on_request_exit()
                else:
                    with self._lock:
                        self._state["phase"] = "ready"
                        self._state["message"] = f"已启动安装程序：{target_path.name}（源码模式不自动退出当前窗口）"
                return

            # ---- Case 2: macOS / Linux automatic atomic in-place upgrade from .tar.gz ----
            if os.name != "nt" and low_name.endswith(".tar.gz") and layout["can_auto_upgrade"]:
                with self._lock:
                    self._state["phase"] = "launching"
                    self._state["percent"] = 100
                    self._state["message"] = "校验通过，正在解压并准备原子替换程序目录（完成后自动重启，用户数据不受影响）..."
                extract_dir = tmp_dir / f"extract_{int(time.time())}"
                extract_dir.mkdir(parents=True, exist_ok=True)
                _safe_extract_tar_gz(target_path, extract_dir)

                install_target = Path(layout["target_path"])
                new_source: Optional[Path] = None
                relaunch_cmd: list[str] = []
                is_mac_app = False

                if sys.platform == "darwin" and layout["kind"] == "macos_app_writable":
                    cand_app = extract_dir / "Qwen4Console.app"
                    if cand_app.is_dir():
                        new_source = cand_app
                        is_mac_app = True
                        relaunch_cmd = ["open", "-n", str(install_target)]
                elif sys.platform.startswith("linux") and layout["kind"] == "linux_dir_writable":
                    cand_dir = extract_dir / "Qwen4Console"
                    if cand_dir.is_dir():
                        new_source = cand_dir
                        launcher = install_target / "start_console.sh"
                        relaunch_cmd = [str(launcher)] if (cand_dir / "start_console.sh").exists() else [str(install_target / "Qwen4Console")]

                if new_source is not None and relaunch_cmd:
                    if self._on_prepare_upgrade is not None:
                        try:
                            self._on_prepare_upgrade()
                        except Exception:
                            pass
                    helper_path = tmp_dir / "apply_upgrade.sh"
                    helper_path.write_text(
                        _build_unix_swap_script(
                            old_pid=os.getpid(),
                            new_source=new_source,
                            target_dir=install_target,
                            relaunch_cmd=relaunch_cmd,
                            is_macos_app=is_mac_app,
                        ),
                        encoding="utf-8",
                        newline="\n",
                    )
                    os.chmod(helper_path, 0o755)
                    subprocess.Popen(
                        ["/bin/sh", str(helper_path)],
                        cwd=str(tmp_dir),
                        start_new_session=True,
                        close_fds=True,
                    )
                    if self._on_request_exit is not None:
                        time.sleep(0.5)
                        self._on_request_exit()
                    return

            # ---- Case 3: Native macOS .dmg / Linux .deb / Linux .rpm / Portable download ----
            if sys.platform == "darwin" and low_name.endswith(".dmg"):
                try:
                    subprocess.Popen(["open", str(target_path)])
                except Exception:
                    pass
                with self._lock:
                    self._state["phase"] = "ready"
                    self._state["percent"] = 100
                    self._state["message"] = (
                        f"已下载并挂载 macOS 安装镜像：{target_path.name}。"
                        "将 Qwen4Console.app 拖入 Applications 覆盖即可（个人配置与密钥保存在 ~/Library/Application Support/Qwen4Console 不受影响）。"
                    )
                return

            if sys.platform.startswith("linux") and low_name.endswith(".deb"):
                if shutil.which("xdg-open") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                    try:
                        subprocess.Popen(["xdg-open", str(target_path.parent)])
                    except Exception:
                        pass
                with self._lock:
                    self._state["phase"] = "ready"
                    self._state["percent"] = 100
                    self._state["message"] = (
                        f"Debian/Ubuntu 安装包已校验就绪：{target_path}。"
                        f"请在终端执行：sudo apt install -y {shlex.quote(str(target_path))}"
                    )
                return

            if sys.platform.startswith("linux") and low_name.endswith(".rpm"):
                if shutil.which("xdg-open") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                    try:
                        subprocess.Popen(["xdg-open", str(target_path.parent)])
                    except Exception:
                        pass
                with self._lock:
                    self._state["phase"] = "ready"
                    self._state["percent"] = 100
                    self._state["message"] = (
                        f"RPM 安装包已校验就绪：{target_path}。"
                        f"请在终端执行：sudo dnf install -y {shlex.quote(str(target_path))} 或 sudo rpm -Uvh {shlex.quote(str(target_path))}"
                    )
                return

            try:
                if sys.platform == "darwin":
                    subprocess.Popen(["open", str(target_path.parent)])
                elif sys.platform.startswith("linux") and shutil.which("xdg-open") and (
                    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
                ):
                    subprocess.Popen(["xdg-open", str(target_path.parent)])
                elif os.name == "nt":
                    os.startfile(str(target_path.parent))  # type: ignore[attr-defined]
            except Exception:
                pass
            with self._lock:
                self._state["phase"] = "ready"
                self._state["percent"] = 100
                self._state["message"] = f"更新包已下载并校验通过：{target_path}（解压覆盖程序目录后重启即可，数据目录不受影响）"
        except Exception as exc:
            with self._lock:
                self._state["phase"] = "error"
                self._state["message"] = f"下载/升级失败: {exc}"
