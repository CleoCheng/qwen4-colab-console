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
- **🛡️ 彻底根治 `colab_exe` 路径误填/拦截导致的“抢占首行即静默崩溃 + 查询会话失败”盲区**：
  - **抢占引擎全面捕获 `OSError` 与未捕获异常**（`colab-gpu-provisioner/colab_provisioner.py`）：`_run_quick_colab` 与 `subprocess.Popen` 均捕获 `OSError` 并以明确状态 `blocked_cli_error` 停抢，顶层兜底捕获未处理异常并把完整报错写入 `provisioner.log` 与 `status.json`，彻底杜绝“只打印一行 `Starting Colab GPU provisioner` 就静默退出”的排障黑盒；
  - **智能规范化与防呆校验 `colab_exe` 路径**（`keepalive/colab_keepalive.py` + `app/backend.py` + `app/accounts.py`）：自动去除路径两端英文引号（如资源管理器“复制文件地址”带入的引号）；误填目录（如 `...\\Scripts`、`...\\.local\\bin` 或 Python 根目录）时自动补全其下的 `colab.exe`，Windows 下填了无后缀 `colab` 自动优先 `colab.exe`；保存设置时对空目录或不存在路径直接给出明确中文拦截提示；
  - **全面兼容 Windows 标准 Python 与 `uv tool` / `pipx` 环境**（`keepalive/colab_keepalive.py`）：`_sibling_venv_python` 支持标准 `pip install google-colab-cli`（`Python312\\Scripts\\colab.exe` → 自动向上定位 `Python312\\python.exe`）及 `uv tool` / `pipx` 跳板目录，告别手动改路径绕过“未找到虚拟环境 Python”；
  - **精准透出真实失败原因**（`keepalive/colab_keepalive.py` + `app/accounts.py` + `app/ui/app.js`）：会话查询或抢占因 `colab.exe` 缺失/填成文件夹/被杀软拦截失败时，卡片与流水线第 1 步直接显示真实原因与 `⚠ CLI 异常` 标记，不再一律笼统提示“检查代理或凭证”。
- **⚡ 继承 v1.3.4 代理/断网精准退避与假 401 自动解红标、v1.3.3 升级无缝续跑部署、v1.3.2 保活/部署内核互斥与僵尸 WebSocket 强杀重试、v1.3.0 Basalt Blackwell 原生加速**。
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
