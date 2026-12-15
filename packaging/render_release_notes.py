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
- **🔒 新增 Colab 401 鉴权失效 & 缺权限全链路检测与自动止损（彻底杜绝超时死循环）**：
  - **抢占引擎修复管道阻塞与 401 识别**（`colab_provisioner.py`）：修复 Windows 下 `colab-cli` 大段异常堆栈填满 4KB stdout 管道导致每轮卡死 150 秒超时（`cancelled_timeout`）的问题；新增后台非阻塞管道读取线程、`colab.log` 实时 401 回扫以及真接口复检（不再仅靠 `colab whoami` 误判恢复），确认 HTTP 401 后立即以 `blocked_auth` 优雅停抢，不再彻夜空转；
  - **积分查询与绑定阶段权限校验**（`colab_keepalive.py`）：识别缺失 `https://www.googleapis.com/auth/colaboratory` 权限的 OAuth 令牌与 `ccu-info HTTP 401` 状态，即使命中旧积分缓存也绝不掩盖 401 报错（同时保留上次缓存余额并标示已过期）；新绑定令牌若缺权限将立即弹窗提醒；
  - **调度器自动停抢与跳过**（`app/scheduler.py`）：新增 **`auth_unauthorized`（鉴权失效 401）** 与 **`provision_timeout_loop`（连续 3 次抢占超时）** 异常监测，自动停止仍在空转的 401 抢占进程，并将失效账号自动移出滚动抢占 / 断线重抢 / 批量「抢占空闲」调度队列；
  - **控制台醒目红标与一键「🔑 重授权」**（`app/ui/`）：401 失效账号卡片高亮红色边框，顶部显示 **`🔒 鉴权失效 (401)`** 与 **`⚠ 401 未授权`** 徽章（缺权限显示 **`⚠ 缺权限`**），并提供一键 **`🔑 重授权`** 按钮直接拉起重新授权流程，重新绑定后自动清除阻断状态。
- **🚀 继承 v1.3.0 Basalt Blackwell 原生加速（NVFP4 / MXFP8 + DFlash 2）与全平台无损自动升级**。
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
