#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate Markdown release notes for GitHub Releases (Windows / macOS / Linux)."""

from __future__ import annotations

import sys
from pathlib import Path


def render(version: str) -> str:
    return f"""## Qwen4 GPU 算力控制台 v{version}

> ⚠️ **授权声明**：本项目依据 **PolyForm Noncommercial License 1.0.0 + 附加合规条款** 发布，**仅限个人学习与技术研究，严禁商用与任何违法违规用途**。

### 全平台安装与自动升级矩阵

| 操作系统与架构 | 原生安装包（推荐首次安装） | 便携 / 应用内自动升级包 |
|---|---|---|
| **Windows 10/11 (x64)** | `Qwen4Console-Setup-v{version}.exe` | `Qwen4Console-Portable-v{version}-win64.zip` |
| **macOS Apple Silicon (M1–M4 / arm64)** | `Qwen4Console-Setup-v{version}-macos-arm64.dmg` | `Qwen4Console-v{version}-macos-arm64.tar.gz` |
| **macOS Intel (x86_64)** | `Qwen4Console-Setup-v{version}-macos-x86_64.dmg` | `Qwen4Console-v{version}-macos-x86_64.tar.gz` |
| **Linux x86_64 (Ubuntu/Debian & RHEL/CentOS/Fedora)** | `Qwen4Console-Setup-v{version}-linux-amd64.deb`<br>`Qwen4Console-Setup-v{version}-linux-x86_64.rpm` | `Qwen4Console-v{version}-linux-x86_64.tar.gz`（含免 sudo `install.sh`） |
| **Linux ARM64 (Ubuntu/Debian & RHEL/CentOS/Fedora)** | `Qwen4Console-Setup-v{version}-linux-arm64.deb`<br>`Qwen4Console-Setup-v{version}-linux-aarch64.rpm` | `Qwen4Console-v{version}-linux-arm64.tar.gz`（含免 sudo `install.sh`） |
| **全平台校验文件** | `SHA256SUMS.txt`（覆盖全部安装包与升级包 SHA-256 哈希） | — |

### 各系统安装与无损升级说明
- **Windows 10/11**：双击 `Qwen4Console-Setup-v{version}.exe` 安装（免管理员权限），后续在右上角点 **「检查更新 → 立即升级」** 自动校验并静默升级；用户数据保存在 `%LOCALAPPDATA%\\Qwen4Console`。
- **macOS (Apple Silicon / Intel)**：双击对应架构的 `.dmg` 将 `Qwen4Console.app` 拖入 **Applications**；首次打开若受系统隔离拦截执行一次 `xattr -dr com.apple.quarantine /Applications/Qwen4Console.app`。后续可直接在应用内点击 **「检查更新 → 立即升级」** 自动校验并原子替换 `.app` 重启；用户数据保存在 `~/Library/Application Support/Qwen4Console`。
- **Linux (桌面 / 无桌面服务器)**：
  - Ubuntu / Debian：`sudo apt install -y ./Qwen4Console-Setup-v{version}-linux-amd64.deb`（ARM64 换 `arm64.deb`）
  - CentOS / Rocky / Fedora：`sudo dnf install -y ./Qwen4Console-Setup-v{version}-linux-x86_64.rpm`（ARM64 换 `aarch64.rpm`）
  - 免 root / 应用内自动升级：解压 `.tar.gz` 后运行 `./install.sh` 安装到 `~/.local/opt/Qwen4Console`，后续应用内一键自动原子替换升级；用户数据保存在 `~/.local/share/Qwen4Console`。

### 本版亮点
- **全平台原生安装与升级包**：新增 macOS `arm64` & `x86_64` 原生 `.app` + `.dmg` 安装镜像、Linux `amd64` & `arm64` 原生 `.deb` + `.rpm` 安装包及免 sudo `install.sh`，并支持 Windows / macOS / Linux 全端应用内 SHA-256 校验自动升级。
- **积分余额与单位分色显示**：余额数值（亮金/橙/玫红）、单位 `CU`（青蓝）、消耗速率（暖橘）与 `/h`（冷灰）清晰区隔。
- **🔄 滚动抢占 & 自动守护引擎**：多账号勾选排序、同时在线底线保障、单账号运行时长限制、默认 12h 回收前 2h 提前预热，以及 **滚动抢占 / 自动保活 / 断线重抢** 三项独立开关。
"""


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: render_release_notes.py <version> <output_path>", file=sys.stderr)
        return 2
    ver = sys.argv[1].lstrip("vV")
    out = Path(sys.argv[2])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(ver), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
