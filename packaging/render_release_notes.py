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
- **🛡️ 彻底根治代理/网络波动被误判为「掉授权 (401)」并锁死界面的假警报问题**：
  - **抢占引擎精准区分“断网/代理波动”与“真正 401/令牌撤销”**（`colab-gpu-provisioner/colab_provisioner.py`）：`google-colab-cli` 在 OAuth 刷新遇到 `ConnectionResetError(10054)` / `SSLEOFError` / `ConnectTimeoutError` 等网络错误时会统一输出误导文案 `No valid default credentials found`。新版在判定前会回查 `colab.log` 真实错误，网络/代理异常时**绝不触发 `blocked_auth` 退出**，改为进入 **`waiting_network`（⚠ 网络波动 · 等待重连）** 退避重连，代理恢复后自动无缝继续抢占；仅在确认真正的 `HTTP 401` / `invalid_grant` / `revoked` 时才停抢报鉴权失效；
  - **令牌自证有效后自动解红标锁死**（`app/accounts.py` + `app/scheduler.py` + `keepalive/colab_keepalive.py` + `app/ui/app.js`）：余额接口将网络/SSL 错误准确归类为 `network_error`（绝不误标 `unauthorized`）；一旦实测 `ccu-info` 返回 `HTTP 200`（`auth_status="ok"`），自动清除磁盘残留的历史 `blocked_auth` 标记并立刻恢复正常状态与「▶ 抢占」按钮，彻底告别网络恢复后仍被迫重新走 Google 授权的烦恼。
- **⚡ 继承 v1.3.3 升级无缝续跑部署与残留 `deploying` 秒级自愈、v1.3.2 保活/部署内核互斥与僵尸 WebSocket 强杀重试、v1.3.0 Basalt Blackwell 原生加速**。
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
