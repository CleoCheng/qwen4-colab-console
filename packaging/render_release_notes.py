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
- **🎯 彻底修复「单机直连模式（免 VPS）」多账号部署成功后界面仍误显示「待部署 / DOWN / 0台」的问题**：
  - **多账号隔离目录单机节点聚合**（`app/backend.py` + `app/ui/app.js`）：修复单机模式下只读取旧全局 `provisioner/state/deploy_result.json` 导致读空的问题，改为直接扫描所有在线绑定账号各自的 `accounts/<id>/provisioner_state/deploy_result.json`，准确渲染直连节点（含 **Basalt NVFP4 / DFlash2** 信息）、顶部「单机直连模式运行中」状态胶囊、KPI 卡片「直连在线 / 单机直连就绪 N 台」以及「节点与 API 接入」页的公网地址与 API Key；
  - **优化 Cloudflare 临时域名 DNS 传播自检**（`colab-gpu-provisioner/deploy_qwen4.py`）：`cloudflared` 启动后先静置 4 秒避免触发 Colab 内部解析器负缓存，并将公网 `/v1/models` 探测窗口从 ~20 秒延长至最多 ~58 秒（18 次 × 3 秒），若 Colab VM 内部仍未解析完成则标注清晰的 DNS 传播说明而非原始报错；
  - **清理单机模式残留的网关状态字段与日志**（`keepalive/colab_provision.py`）：单机部署完成后 `pipeline_status.json` 明确记录 `mode="standalone"`、`cloudflare_url`、`standalone_ready`，不再写入误导性的 `node_registered: false`、`healthy_nodes: 0` 或 `port=?` 网关日志。
- **🛡️ 继承 v1.3.6 滚动调度器 `Colab CLI` 异常自动暂停与恢复续跑、v1.3.5 `colab_exe` 路径智能防呆与异常落盘、v1.3.4 代理波动退避与假 401 自动解红标、v1.3.0 Basalt Blackwell 原生加速**。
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
