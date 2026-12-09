#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate Markdown release notes for GitHub Releases."""

from __future__ import annotations

import sys
from pathlib import Path


def render(version: str) -> str:
    return f"""## Qwen4 GPU 算力控制台 v{version}

### 安装与升级方式
- **Windows 安装版（推荐）**：下载 `Qwen4Console-Setup-v{version}.exe` 双击安装（无需管理员权限，默认安装至 `%LOCALAPPDATA%\\Programs\\Qwen4Console`）。
  - 后续发版后，只需在应用右上角点击 **「检查更新」→「立即下载并静默升级」** 即可自动校验 `SHA256SUMS.txt` 并无损升级。
  - 所有个人配置、API Key、SSH 隧道密钥与日志独立保存在 `%LOCALAPPDATA%\\Qwen4Console`，升级与重装不会覆盖你的数据。
- **绿色便携版**：下载 `Qwen4Console-Portable-v{version}-win64.zip` 解压即可运行（数据保存在同目录 `data/` 下）。
- **校验文件**：`SHA256SUMS.txt` 提供各安装包 SHA-256 哈希校验值。

### 核心能力
- **双模式可选**：支持 **单机直连模式（免 VPS，自动出 Cloudflare 公网 API）** 与 **多节点 VPS 负载均衡模式** 一键切换。
- **节点实时硬件监控**：实时展示各节点 GPU 型号与显存占用、CPU 型号与核数、系统内存、磁盘空间、量化 / KV / 上下文参数以及实际运行时长。
- **节点凭证与脱敏保护**：每个节点卡片展示**所属账号（默认脱敏显示，可一键显隐/复制）**、OpenAI / Anthropic / 直连隧道 URL、模型名与可显隐 API Key；右上角提供全局 **「🔒 脱敏: 开/关」** 一键开关，截图/录屏零泄漏。
- **应用内 Google Colab 账号授权与切换**：内置图形化 OAuth2 授权窗口，一键生成/复制授权链接或调起默认浏览器，粘贴授权码（`4/0A...`）即刻完成授权并自动识别账号余额与可用 GPU，无需命令行操作。
- **全自动算力流水线**：Colab GPU 自动抢占 → 无头编译与防 KV 溢出部署（768K `q8_0` KV + `safe_kv_pool`）→ 持久保活（30s 心跳流 + 孤儿流自愈 + 无黑窗自动守护）。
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
