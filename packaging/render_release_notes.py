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
- **🚀 抢占引擎效率大幅提速（实测有效排队占空比由 `53.8%` 提升至 `~89%`，每小时多 ~65% 抢占机会，OAuth 换票流量直降 95%+）**：
  - **纯标准库常驻 Keep-Alive 直连抢占**（`colab-gpu-provisioner/colab_provisioner.py`）：ADC 多账号抢占在进程内缓存 OAuth2 Access Token（约 57 分钟仅刷新一次）并复用持久化 HTTPS Keep-Alive 隧道连接，彻底省去每轮冷启动 `colab.exe`、重复 `POST /token` 与重复 TLS 握手（高延迟代理下每轮直接省 4–6 秒）；
  - **消除明确 `HTTP 503` 后的冗余空转**（`colab-gpu-provisioner/colab_provisioner.py`）：收到 Colab 明确拒单 `503` 时不再每轮强睡 2 秒并额外起进程查 `colab sessions`（改为每 15 轮定期安全对账，成功/超时/412 仍立刻对账）；且对服务端已排队 ≥15 秒才返回的 `503` 改用 `2.0–4.5s` 短抖动冷却（秒级快失败仍保留 `10–20s` 防刷屏）。
- **🔧 彻底修复孤儿实例 `[?]` 无法释放/部署、以及 `HTTP 412` 死循环空转**：
  - **孤儿实例精准释放与收编**（`keepalive/colab_provision.py` + `keepalive/colab_keepalive.py` + `colab-gpu-provisioner/colab_provisioner.py`）：点「⏏ 释放」/「↻ 释放重抢」遇到网页端创建的孤儿实例（会话名为 `?`）时，自动改传真实 `endpoint` 执行 `colab stop -s <endpoint>`，CLI 失败时再走直连 `/tun/m/unassign/<endpoint>` 兜底，并把失败退出码如实回传给界面；「释放重抢」若旧实例未释放成功会立即中止，绝不顶着旧机死循环撞 412；部署时自动收编孤儿会话（打包版同样生效）；
  - **`HTTP 412` 占坑精准停机**（`colab-gpu-provisioner/colab_provisioner.py` + `app/scheduler.py` + `app/accounts.py` + `app/ui/app.js`）：抢占遇到 `412` 且存在其他活跃实例占坑时自动以 `blocked_session_limit`（`⚠ 会话占坑 (412)`）停抢提示先释放，旧实例释放后自动解封。
- **🛡️ 根治 Windows 管理员/普通权限混跑导致 `.lock` 报 `WinError 5` 假异常**：
  - **`list_sessions` 只读直连兜底 + 锁文件 ACL 自动放宽**（`keepalive/colab_keepalive.py` + `app/accounts.py`）：当 `filelock 4.x` 的 `settings.json.lock` / `sessions.json.lock` 因历史管理员运行导致普通权限窗口报 `WinError 5` 时，`list_sessions` 自动走只读直连 REST API 查询真实会话，不再把健康在线节点误标为红标「异常」并灰掉全部操作按钮；管理员权限运行时自动放宽 `.lock` 权限预防冲突。
- **⚡ 继承 v1.3.7 单机直连模式多账号节点聚合、v1.3.6 调度器 CLI 异常止损、v1.3.4 代理波动退避、v1.3.0 Basalt Blackwell 原生加速**。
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
