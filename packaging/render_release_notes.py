#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate Markdown release notes for GitHub Releases (Windows / macOS / Linux)."""

from __future__ import annotations

import sys
from pathlib import Path


def render(version: str) -> str:
    return f"""## Qwen4 GPU 算力控制台 v{version}

> ⚠️ **授权声明**：本项目依据 **PolyForm Noncommercial License 1.0.0 + 附加合规条款** 发布，**仅限个人学习与技术研究，严禁商用与任何违法违规用途**。

### 多平台下载与升级方式
- **Windows 10/11**：
  - 安装版（推荐）：`Qwen4Console-Setup-v{version}.exe`（免管理员权限，应用右上角点 **「检查更新 → 立即升级」** 可自动校验 `SHA256SUMS.txt` 无损静默升级；用户数据保存在 `%LOCALAPPDATA%\\Qwen4Console`）。
  - 绿色便携版：`Qwen4Console-Portable-v{version}-win64.zip`（解压即用，数据存在同目录 `data/`）。
- **macOS (Apple Silicon / Intel)**：
  - 下载 `Qwen4Console-v{version}-macos-arm64.tar.gz` 解压，首次执行 `xattr -dr com.apple.quarantine Qwen4Console` 后双击 `start_console.command` 启动（用户数据独立保存在 `~/Library/Application Support/Qwen4Console`，后台自动注册 `LaunchAgent` 守护）。
- **Linux (Ubuntu / Debian / CentOS / 无桌面服务器)**：
  - 下载 `Qwen4Console-v{version}-linux-x86_64.tar.gz` 解压，运行 `./start_console.sh`（有桌面自动弹出应用窗口，无桌面服务器自动启动 `--web --no-browser` 本地 Web 控制台；用户数据保存在 `~/.local/share/Qwen4Console`，后台自动注册 `crontab` 守护）。
- **校验文件**：`SHA256SUMS.txt` 提供全部平台安装包的 SHA-256 哈希值。

### 核心能力一览
- **🔄 滚动抢占 & 自动守护引擎**：支持多账号勾选加入滚动队列、设定**同时在线台数**、**单账号时长上限（默认不限时）**与**默认 12h 回收前 2h 自动预热抢占**；内置 **滚动抢占 / 自动保活 / 断线自动重抢** 三项独立快捷开关。
- **零外层滚动条双栏桌面工作台**：左栏多账号池 + 右栏聚焦流水线与「实时日志 / 在线节点」双标签面板，`1340×860` 至 `1020×680` 缩放不乱行、零外层滚动条。
- **跨平台全套守护**：Windows 计划任务 / macOS `launchd` LaunchAgent / Linux `crontab` 每 2 分钟自动巡检；直连失败自动回退系统代理 + 网关 3 次失败防抖。
- **多账号隔离 & 跨设备复用令牌**：控制台内一键 OAuth2 授权或粘贴 `qwen4-auth-v1:...` 跨设备令牌，实时金黄色积分余额 (CU) + 节点显存/CPU/内存/磁盘图标进度条 + 实时部署进度条 + 全局脱敏保护。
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
