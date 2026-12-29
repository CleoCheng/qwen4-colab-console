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
- **⏰ 新增每日易抢时段提前轮换换新规则**（`app/scheduler.py`、`app/ui/`）：
  - 默认启用每日 **`05:00-09:00`、`17:00-20:00`**（本地时间，可在「⚙ 滚动规则」中自由开关和自定义时段与小时阈值）：在此易抢窗口内，任何已在线超过 **10 小时** 的实例会立即触发提前抢占换新；
  - 多账号池下自动拉起下一备选账号抢占，待新实例部署就绪后无断档回收旧实例并**重新从 0h 计时**（单账号无备选时在窗口内直接释放重抢并重新计时），避开高峰期难抢的尴尬；即使新实例在窗口结束几分钟后才部署完成，仍会平稳收尾不遗留多余节点。
- **🛡️ 修复滚动调度偶发查询超时误判掉线 & 调度日志展示优化**（`app/scheduler.py`、`app/ui/app.js`）：
  - 当账号轮询因瞬时代理抖动或接口超时返回错误时，保留其在线状态与启动计时，不再误判掉线触发多余的 `滚动断线补位`；
  - 「最近滚动调度记录」改为**最新记录显示在最上方**，参数保存时同步记录策略变更明细，预热日志准确归属对应临期账号；新实例部署期间（`deploying`）不再提前回收旧节点，确保零断档切换。
- **🔧 修复多平台自动构建发布阻塞**（`.github/workflows/release.yml`）：
  - Apple Silicon 构建 runner 由易拥堵的 `macos-latest` 切换为稳定的 `macos-15`，且发布步骤不再因单一 macOS 托管机排队超时而被整批跳过。
- **🚀 完整包含 v1.3.9 并发达标自动收口停抢 & v1.3.8 常驻 Keep-Alive 高速抢占（占空比 ~89%、OAuth 流量降 95%+）、孤儿 `[?]` 精准释放与收编、HTTP 412 占坑自动停机、Windows `.lock` WinError 5 只读直连兜底**。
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
