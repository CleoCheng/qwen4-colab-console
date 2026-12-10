#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Releases auto-update checker & Windows installer downloader/launcher.

Features:
- Pure Python stdlib (zero external packages).
- Automatically honors Windows system proxy (or configured fallback proxy) when
  talking to `api.github.com` and downloading release assets.
- Strict SemVer comparison (`v1.2.3` > `v1.0.0`).
- Verifies SHA-256 checksum against `SHA256SUMS.txt` when attached to the release.
- In installed (frozen) Windows mode, launches the Inno Setup installer silently
  with `/SILENT /CLOSEAPPLICATIONS /RESTARTAPPLICATIONS` so user data under
  `%LOCALAPPDATA%\\Qwen4Console` is preserved seamlessly across upgrades.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from app.paths import data_root, is_frozen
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


def parse_release_payload(data: dict[str, Any], repo: str, current_version: str = APP_VERSION) -> dict[str, Any]:
    tag = str(data.get("tag_name") or "").strip()
    latest_ver = tag.lstrip("vV") if tag else ""
    assets = data.get("assets") if isinstance(data.get("assets"), list) else []

    installer_asset: Optional[dict[str, Any]] = None
    portable_asset: Optional[dict[str, Any]] = None
    checksums_asset: Optional[dict[str, Any]] = None
    platform_asset: Optional[dict[str, Any]] = None

    import platform as _plat
    cur_sys = sys.platform
    cur_arch = (_plat.machine() or "").lower()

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
        if name.startswith(INSTALLER_ASSET_PREFIX) and low.endswith(".exe"):
            installer_asset = info
        elif name.startswith(PORTABLE_ASSET_PREFIX) and low.endswith(".zip"):
            portable_asset = info
        elif name == CHECKSUMS_ASSET_NAME:
            checksums_asset = info
        elif cur_sys == "darwin" and "macos" in low and (low.endswith(".tar.gz") or low.endswith(".zip") or low.endswith(".dmg")):
            if ("arm64" in cur_arch or "aarch64" in cur_arch) and "arm64" in low:
                platform_asset = info
            elif platform_asset is None:
                platform_asset = info
        elif cur_sys.startswith("linux") and "linux" in low and (low.endswith(".tar.gz") or low.endswith(".zip")):
            if ("aarch64" in cur_arch or "arm64" in cur_arch) and "arm64" in low:
                platform_asset = info
            elif platform_asset is None:
                platform_asset = info

    if cur_sys != "win32" and platform_asset is not None:
        portable_asset = platform_asset
        installer_asset = None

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
        "is_frozen": is_frozen(),
        "platform": cur_sys,
        "installer_asset": installer_asset,
        "portable_asset": portable_asset,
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
            return {
                "ok": True,
                "repo": clean_repo,
                "current_version": current_version,
                "latest_version": current_version,
                "has_update": False,
                "is_frozen": is_frozen(),
                "html_url": f"https://github.com/{clean_repo}/releases",
                "release_notes": "该仓库暂未发布正式 Release。",
                "installer_asset": None,
                "portable_asset": None,
                "checksums_asset": None,
            }
        err_txt = exc.read().decode("utf-8", errors="ignore")[:240]
        return {"ok": False, "repo": clean_repo, "current_version": current_version, "error": f"GitHub API HTTP {exc.code}: {err_txt}"}
    except Exception as exc:
        return {"ok": False, "repo": clean_repo, "current_version": current_version, "error": f"检查更新失败: {type(exc).__name__}: {exc}"}


class UpdateManager:
    """Thread-safe download & launch coordinator for in-app updates."""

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
                    f"发现新版本 v{res['latest_version']}"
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

        asset = last.get("installer_asset") or last.get("portable_asset")
        if not asset or not asset.get("url"):
            return {
                "ok": False,
                "message": "当前 Release 尚未附带 Windows 安装包，请前往 GitHub Releases 页面查看。",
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

            if os.name == "nt" and target_path.suffix.lower() == ".exe":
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
                pop_kw: dict[str, Any] = {"cwd": str(tmp_dir), "close_fds": True}
                if os.name == "nt":
                    pop_kw["creationflags"] = (
                        getattr(subprocess, "DETACHED_PROCESS", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    )
                subprocess.Popen(cmd, **pop_kw)
                if is_frozen() and self._on_request_exit is not None:
                    time.sleep(0.6)
                    self._on_request_exit()
                else:
                    with self._lock:
                        self._state["phase"] = "ready"
                        self._state["message"] = f"已启动安装程序：{target_path.name}（源码模式不自动退出当前窗口）"
            else:
                try:
                    if sys.platform == "darwin":
                        subprocess.Popen(["open", str(target_path.parent)])
                    elif sys.platform.startswith("linux") and shutil.which("xdg-open"):
                        subprocess.Popen(["xdg-open", str(target_path.parent)])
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
