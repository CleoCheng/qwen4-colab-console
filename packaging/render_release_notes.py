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
- **🚀 新增 NVIDIA Blackwell 原生推理引擎 `Basalt`（NVFP4 / MXFP8 + DFlash 2 极速加速）**：
  - 支持在配置页「推理引擎」一键切换 **`智能加速 (auto)` / `Basalt 原生` / `llama.cpp 通用`**：在 **Colab G4（RTX PRO 6000 Blackwell, `sm_120`）** 上自动部署官方预编译 `Basalt v0.7.3`（免编译 ~2 秒装完），非 Blackwell 显卡（如 H100 `sm_90`）自动无感回退 `llama.cpp`；
  - 实测同机同题（`OpenUncensored` 破甲版 Qwen4-35B-A3B）生成速度从 `239 tok/s` 跃升至 **`606 tok/s`（~2.54x）**，显存占用从 `75.4 GiB` 骤降至 **`21.7 GiB`**，支持开出 **512K × 2 槽（1M 总上下文）**、原生 OpenAI / Anthropic `/v1/messages` 工具调用、Vision 视觉与 RAM 对话前缀缓存；
  - 内置 4 套 Basalt 模型包预设（`OpenUncensored 校准 NVFP4 + Q8Dense + DFlash2`、`SC117 Abliterated NVFP4`、`SC117 Abliterated MXFP8 近无损`、官方原版）及 `dflash2 / dmtp / mtp / off` 投机解码与 `nvfp4` KV 选项；
  - 新增直连 HTTPS `curl -C -` 断点续传下载回退，彻底规避 Colab 共享 IP 下载 HF 权重触发 Xet CDN 429 限流问题。
- **🌐 多节点网关全面兼容 Basalt**（`dreammeet_gateway.py`）：
  - 兼容 Basalt `/slots` 字符串状态（`"idle"` / `"decoding"` / `"prefill"`，修复旧版把 `"idle"` 误计为忙碌槽位问题）、`/health` 的 `loaded` 校验与 `/props` 引擎/NVFP4/MXFP8 识别；控制台节点卡片新增 **`⚡ Basalt`** 与 **`DFLASH2 / DMTP 加速`** 徽章。
- **⚡ 继承 v1.2.7 加载提速与防误触锁定**：重启热缓存 + 并发轮询（~15s → ~2.4–3.4s）以及启动/切回应用期间写操作按钮全链路锁定。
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
