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
- **⚡ 重启与切回应用加载提速（~15s → ~2.4–3.4s）**：
  - 多账号池有绑定账号时，轮询与刷新直接跳过旧版单账号 6–8 秒串行 keyring 查询；
  - 单账号内 `list_sessions` 与余额查询改为并发，且在线实例直接走纯 Python HTTP 查远端 Jupyter 内核（免去每台重复拉起 ~2.1s 的 `colab status` 子进程）；批量 `refresh_all` 与全局刷新全部并发化；
  - 网关探活优化超时与代理自动切换（直连慢于 2.5s 自动切代理 180s），并在收到 `/_gateway/status` 首包后立即解锁；
  - 持久化账号与网关热缓存（`runtime_snapshot_cache.json` / `gateway_snapshot_cache.json`），重启 50ms 内预显真实结构不再闪假「待命」；同步期前端轮询自适应提速至 420ms。
- **🛡 加载与切回应用期间全链路防误触锁定**：
  - 所有静态写操作按钮与策略开关初始默认 `disabled`，启动核验、单账号同步、点击刷新与操作执行期间屏蔽全部变更类按钮（只读浏览、复制、查日志保持可用）并显示 **「↻ 同步中...」**；
  - 监听窗口切回（`visibilitychange` / `focus`）与切回总览页：离开超 1.5s 返回时当前事件帧同步锁住按钮，立即拉取最新快照（过期超 15s 自动触发轻量 `refresh_soft`），数据落定后再经 260ms 防抖保护窗解锁，彻底杜绝因数据延迟导致的误点击。
- **🔧 继承 v1.2.5 / v1.2.6 核心能力**：包含异常监测与自动自愈、OAuth 最小 scope 积分查询修复、跨设备令牌兼容与全平台无损自动升级。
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
