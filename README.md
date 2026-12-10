# Qwen4 GPU 算力控制台 (Qwen4 Colab Console)

<p>
  <a href="https://github.com/CleoCheng/qwen4-colab-console/releases/latest">
    <img src="https://img.shields.io/github/v/release/CleoCheng/qwen4-colab-console?style=flat-square&color=38bdf8" alt="Latest Release" />
  </a>
  <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-6366f1?style=flat-square" alt="Platform" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square" alt="Python" />
  <a href="./LICENSE">
    <img src="https://img.shields.io/badge/License-PolyForm%20Noncommercial%201.0.0-f59e0b?style=flat-square" alt="Noncommercial License" />
  </a>
</p>

> ⚠️ **授权与合规声明**：本项目采用 **PolyForm Noncommercial License 1.0.0 + 附加合规条款** 发布，**仅限个人学习、技术研究与非商业用途；严禁任何形式的商业使用、转售收费，严禁用于任何违法违规、恶意滥用或违反第三方平台服务条款的场景**。详见底部 [许可协议与免责声明](#许可协议与免责声明)。

跨平台（**Windows / macOS / Linux**）一站式 **Google Colab 多账号并行 & 滚动抢占 + Qwen4-35B-A3B 无头优化部署 + 持久防回收保活 + 可选多节点负载均衡网关** 运维控制台。

---

## 两种运行模式（按需选择）

| 维度 | 单机直连模式（默认，免 VPS） | 多节点负载均衡模式（可选，需 1 台 VPS） |
|---|---|---|
| **所需资源** | 仅需 Google Colab 账号，**零服务器成本** | Google Colab 账号 + 1 台 Debian/Ubuntu VPS |
| **公网访问** | 部署后自动拉起 Cloudflare Quick Tunnel | 所有节点经 SSH 反向隧道端口池汇入统一 HTTPS 域名 |
| **多机扩容** | 每账号独立直连地址 | 任意多台 Colab / Linux GPU 自动聚合、按 KV 槽位负载均衡与故障切换 |
| **适用场景** | 个人开箱即用、快速体验 | 多账号滚动高可用、固定入口接入 Codex / Claude Code |

---

## 系统架构与自动化流水线

```mermaid
flowchart LR
  UI["Qwen4 算力控制台<br/>(Windows / macOS / Linux)"]
  SCHED["滚动抢占调度器<br/>(提前预热 / 并发兜底 / 断线重抢)"]
  A1["Google 账号 #1..#N<br/>(隔离凭证 & 独立保活)"]
  VM["Colab GPU 实例集群<br/>(llama-server Q8_0 + 768K KV)"]
  CF["Cloudflare Quick Tunnel<br/>(单机直连，免 VPS)"]
  GW["可选 VPS 负载均衡网关<br/>(固定域名 / KV 亲和 / 故障切换)"]
  CLI["客户端接入<br/>(Codex / Claude Code / Cursor)"]

  UI --> SCHED --> A1 --> VM
  VM -. 单机模式 .-> CF --> CLI
  VM -- "多节点模式 (SSH 反向隧道)" --> GW --> CLI
```

---

## 核心特性

- **🔄 滚动抢占 & 自动守护引擎（`v1.2.0+`）**
  - 在账号列表中直接**勾选多个账号加入滚动队列**，支持自由调整轮换顺位；
  - 支持设置 **同时在线账号个数**（抢占与轮换期间至少保持目标台数在线）、**单账号运行时长上限**（默认 `0` = 不限时，运行至自动回收；设为如 `6h` 则到期且替代实例就绪后自动回收轮换）；
  - 支持 **提前预热窗口**（默认在 12h 回收周期上限前 **提前 2 小时** 自动启动下一账号抢占，实现无缝热切换）；
  - 顶部内置 **「滚动抢占」「自动保活」「断线重抢」** 三个独立快捷开关，随时一键启停。
- **跨平台全套守护（Windows / macOS / Linux）**
  - **Windows**：用户级计划任务（免管理员权限，无黑窗每 2 分钟巡检）+ 原生安装版应用内静默升级；
  - **macOS**：`~/Library/LaunchAgents/com.qwen4console.watchdog.plist`（`launchd` 每 2 分钟自动守护）；
  - **Linux**：用户级 `crontab` 自动守护，支持桌面 GUI 模式与无桌面服务器 `--web --no-browser` 模式。
- **零滚动条双栏桌面工作台**
  - 严格锁定视口高度，左栏多账号池 + 右栏聚焦流水线与「实时日志 / 在线节点」双标签面板，收缩窗口不乱行。
  - 部署期间实时解析远端日志展示编译、权重下载百分比与耗时进度条；节点硬件以 **图标 + 彩色进度条** 展示显存/CPU/内存/磁盘；账号与节点积分 (CU) 采用独立金黄色高亮显示。
- **多账号隔离 & 跨设备复用令牌**
  - 内置一键生成 Google OAuth2 授权链接 → 粘贴授权码直接绑定；支持导出 **跨设备复用令牌 (`qwen4-auth-v1:...`)**，粘贴到其他电脑免登录导入。
  - 全局 **🔒 脱敏开关**（默认开启），自动遮蔽邮箱与 API Key；网关探活内置直连失败自动回退系统代理 + 连续 3 次失败防抖。

---

## 分系统安装与操作手册

> 无论使用哪种系统，前置均需安装官方 [`google-colab-cli`](https://pypi.org/project/google-colab-cli/)（国内环境请开启系统代理后再绑定账号与抢占）。

### 一、Windows 10 / 11 操作手册（推荐安装版）

1. **安装前置依赖**：
   ```powershell
   pip install google-colab-cli
   ```
   > 若使用 `uv` / `pipx` / 独立 venv 安装，启动控制台后在 **「参数与调优配置」→「网关、保活与系统设置」→「Colab CLI 路径」** 填入 `colab.exe` 完整路径即可。
2. **下载并安装**：
   - 前往 [Releases 最新版本](https://github.com/CleoCheng/qwen4-colab-console/releases/latest) 下载：
     - **安装版（推荐）**：`Qwen4Console-Setup-vX.Y.Z.exe`（免管理员权限，默认装于 `%LOCALAPPDATA%\Programs\Qwen4Console`，支持应用内自动升级）
     - **绿色便携版**：`Qwen4Console-Portable-vX.Y.Z-win64.zip`（解压后数据保存在同目录 `data/` 下）
3. **数据与守护机制**：
   - 个人配置、多账号凭证、SSH 密钥与日志统一保存在 `%LOCALAPPDATA%\Qwen4Console`，**升级绝不覆盖数据**；
   - 启动保活后自动注册 Windows 计划任务 `Qwen4ColabKeepaliveWatchdog`（每 2 分钟无黑窗巡检，关闭控制台窗口不影响后台任务）。
4. **应用内一键升级**：点击右上角 **「检查更新」→「立即下载并升级」**，自动校验 `SHA256SUMS.txt` 并静默升级重启。

---

### 二、macOS 操作手册（Apple Silicon M1–M4 / Intel）

1. **安装前置依赖**：
   ```bash
   # 建议使用 pipx / uv 或独立 venv 安装（避免污染系统 Python）
   brew install pipx    # 如尚未安装 pipx
   pipx install google-colab-cli
   # 验证可执行文件路径（控制台会自动探测 ~/.local/bin/colab 与 /opt/homebrew/bin/colab）
   which colab
   ```
2. **方式 A：安装镜像 `.dmg`（推荐，支持 Apple Silicon 与 Intel 双架构）**：
   - 前往 [Releases 最新版本](https://github.com/CleoCheng/qwen4-colab-console/releases/latest) 下载对应芯片的安装镜像：
     - Apple Silicon (M1/M2/M3/M4)：`Qwen4Console-Setup-vX.Y.Z-macos-arm64.dmg`
     - Intel Mac：`Qwen4Console-Setup-vX.Y.Z-macos-x86_64.dmg`
   - 双击挂载 `.dmg`，将 **`Qwen4Console.app`** 拖入 **Applications（应用程序）**。
   - 首次启动如遇未公证隔离提示，在终端执行一次：
     ```bash
     xattr -dr com.apple.quarantine /Applications/Qwen4Console.app
     ```
3. **方式 B：便携压缩包（`.tar.gz`）或源码运行**：
   ```bash
   # 便携包：解压后同样包含 Qwen4Console.app 与 start_console.command
   tar -xzf Qwen4Console-v*-macos-*.tar.gz
   xattr -dr com.apple.quarantine Qwen4Console.app
   open Qwen4Console.app
   ```
4. **应用内一键升级与数据守护**：
   - 个人数据独立存放在 `~/Library/Application Support/Qwen4Console`（升级绝不丢失数据）；
   - 点击控制台右上角 **「检查更新 → 立即下载并自动升级」**，自动校验 `SHA256SUMS.txt` 并原子替换 `.app` 重启（如当前目录无写权限则自动下载并挂载 `.dmg`）；
   - 启动保活后自动注册 macOS `LaunchAgent`（`~/Library/LaunchAgents/com.qwen4console.watchdog.plist`），每 2 分钟及登录后自动巡检。

---

### 三、Linux 操作手册（Ubuntu / Debian / CentOS / Rocky / Fedora / 无桌面服务器）

> 同时提供 **`x86_64 (amd64)`** 与 **`ARM64 (aarch64)`** 双架构安装包（`.deb` / `.rpm` / 免 sudo `.tar.gz`）。

#### 1. 原生系统安装包（推荐桌面端 & 服务器通用）

```bash
# 1) 安装前置依赖
pipx install google-colab-cli   # 或 python3 -m venv ~/.venv-colab && ~/.venv-colab/bin/pip install google-colab-cli

# 2a) Ubuntu / Debian (.deb 安装包，自动创建桌面快捷方式与 qwen4-console 命令)
sudo apt install -y ./Qwen4Console-Setup-vX.Y.Z-linux-amd64.deb      # ARM64 替换为 arm64.deb
qwen4-console

# 2b) CentOS / Rocky / Fedora / RHEL (.rpm 安装包)
sudo dnf install -y ./Qwen4Console-Setup-vX.Y.Z-linux-x86_64.rpm     # ARM64 替换为 aarch64.rpm
qwen4-console
```

#### 2. 免 root 用户级安装（支持应用内一键自动升级）

```bash
tar -xzf Qwen4Console-vX.Y.Z-linux-x86_64.tar.gz   # ARM64 替换为 arm64.tar.gz
cd Qwen4Console
./install.sh          # 安装到 ~/.local/opt/Qwen4Console 与 ~/.local/bin/qwen4-console（无需 sudo）
qwen4-console
```
> - 有桌面环境时自动以 Chrome / Chromium / Edge `--app` 窗口打开，无桌面环境自动切换 `--web --no-browser` 模式。
> - 通过 `install.sh` 安装在用户目录时，支持控制台内点击 **「检查更新 → 立即下载并自动升级」** 自动校验并原子替换重启；通过 `.deb`/`.rpm` 安装在 `/opt/qwen4-console` 时，应用内检查更新会自动下载校验对应 `.deb`/`.rpm` 并给出升级命令。

#### 3. 无桌面 Linux 服务器（Headless VPS，24×7 无人值守）

- **方式 A：Web 控制台 + SSH 端口转发访问**：
  ```bash
  # 在服务器上启动无浏览器 Web 控制台（固定监听本机回环 127.0.0.1:18899）
  nohup qwen4-console --web --no-browser --port 18899 > console.log 2>&1 &
  # 在本地电脑通过 SSH 隧道安全打开控制台 UI：
  ssh -L 18899:127.0.0.1:18899 user@your-linux-server
  # 随后本地浏览器访问 http://127.0.0.1:18899/ 即可像桌面端一样操作多账号与滚动抢占！
  ```
- **方式 B：纯命令行无人值守脚本**（仓库 `colab-gpu-provisioner/` 已内置）：
  - `linux_auto_deploy.sh`：自动停保活 → 无头部署模型 → 回连网关 → 恢复保活；
  - `linux_ensure_provision.sh`：配合 `*/3 * * * *` cron 自动检测掉线并重抢；
  - `linux_report_balance.py`：配合 `* * * * *` cron 实时向网关上报账号剩余积分。
- **数据与守护机制**：
  - 个人数据统一保存在 `~/.local/share/Qwen4Console`（支持 `XDG_DATA_HOME` 或 `QWEN4_DATA_DIR` 覆盖，升级绝不覆盖数据）；
  - 启动保活后自动向当前用户 `crontab` 注册每 2 分钟巡检条目（`# Qwen4ColabKeepaliveWatchdog`），可通过 `crontab -l` 查看。

---

## 快速使用指南（全平台通用）

1. **绑定 1 个或多个 Google 账号**：
   - 点击左栏 **「+ 绑定账号」**：首次绑定点「在默认浏览器打开」完成 Google 授权并粘贴 `4/0A...` 授权码；
   - 多台设备同步同一账号：在已绑定设备点 **「📋 令牌」** 复制 `qwen4-auth-v1:...` 长效复用令牌，直接粘贴到另一台设备的绑定框即可免登录绑定。
2. **开启滚动抢占（推荐多账号场景）**：
   - 在左栏勾选参与滚动轮换的账号（或在 **「⚙ 滚动规则」** 中批量选择并调整顺位）；
   - 设置 **同时在线账号个数**（如 `2`）、**单账号运行时长限制**（默认 `0` 不限时，或设如 `6` 小时）、**默认回收周期**（默认 `12` 小时）与 **提前预热窗口**（默认 `2` 小时）；
   - 打开 **「滚动抢占」「自动保活」「断线重抢」** 开关，控制台即自动维持目标在线台数并在回收前 2 小时提前抢占下一账号无缝接管。
3. **接入客户端**：
   - 在右栏切换 **「⬢ 在线节点」** 或左侧 **「节点与 API 接入」**，一键复制 **OpenAI API**（Codex / Cursor / CherryStudio）、**Anthropic API**（Claude Code）与 **API Key**。

| 客户端 | 协议类型 | Base URL | Model |
|---|---|---|---|
| **Codex / Cursor / CherryStudio / OpenAI SDK** | OpenAI 兼容 | 复制 `OpenAI API`（以 `/v1` 结尾） | `Qwen4-35B-A3B-Uncensored` |
| **Claude Code / Anthropic SDK** | Anthropic 兼容 | 复制 `Anthropic API`（不带 `/v1`） | `Qwen4-35B-A3B-Uncensored` |

---

## 从源码运行与开发测试

```bash
git clone https://github.com/CleoCheng/qwen4-colab-console.git
cd qwen4-colab-console
python3 -m pip install -r requirements-dev.txt

# 零泄漏安全检查 + 全量单元测试
python3 scripts/leak_check.py
pytest -v

# 启动桌面控制台
python3 app/desktop_app.py
```

---

## 目录结构

```text
qwen4-colab-console/
├── app/                     # 跨平台控制台核心（零依赖本地 HTTP API + 多账号池 + 滚动调度 + 前端）
│   ├── accounts.py          # 多账号隔离凭证管理、并行抢占/部署进度解析与智能批量调度
│   ├── scheduler.py         # 滚动抢占引擎（预热窗口 / 并发兜底 / 时长轮换 / 自动保活 / 断线重抢）
│   ├── backend.py           # 状态聚合器（双模式 + 抗抖动代理回退 + 积分回填 + 硬件遥测）
│   ├── desktop_app.py       # Windows / macOS / Linux 桌面窗口与无弹窗 --worker 入口
│   ├── paths.py             # 跨平台数据目录解析与脚本 LF 规范化
│   ├── server.py            # 127.0.0.1 本地 API 服务（X-App-Token CSRF 防护）
│   ├── updater.py           # 多平台 GitHub Releases 检测、SHA-256 校验与升级
│   └── ui/                  # 零滚动条深色双栏工作台前端（index.html / app.js / styles.css）
├── keepalive/               # 跨平台流水线调度与 v2.10 持久保活守护（Task Scheduler / launchd / cron）
├── colab-gpu-provisioner/   # GPU 抢占器、无头部署、反向隧道脚本、CC Switch 同步及 Linux 无人值守脚本
├── dreammeet-gateway/       # 可选 VPS 多节点负载均衡网关（纯 Python 3 标准库 + BBR + 遥测）
├── packaging/               # Windows / macOS / Linux 打包脚本与 Inno Setup / PyInstaller 配置
├── scripts/leak_check.py    # 自动化防泄漏安检（CI 强制拦截密钥/IP/邮箱/个人配置）
├── docs/
│   ├── CONFIGURATION.md     # 全部可配置项完整手册
│   └── VPS_GATEWAY.md       # 可选 VPS 多节点负载均衡网关部署指南
├── LICENSE                  # PolyForm Noncommercial License 1.0.0 + 附加合规条款
└── NOTICE                   # 版权、非商用与禁止违法违规使用声明
```

---

## 许可协议与免责声明

本项目依据 [**PolyForm Noncommercial License 1.0.0**](LICENSE)（非商业软件许可协议）及附加合规使用限制公开发布，版权所有 © 2026 CleoCheng（详见 [NOTICE](NOTICE)）：

- ✅ **允许**：个人学习、技术研究、实验测试、非营利教学/科研用途下的免费使用、修改与非商业分发（分发时须保留 `LICENSE` 与 `NOTICE`）。
- ❌ **严禁商用**：未经版权持有人书面许可，**严禁任何形式的商业使用**，包括但不限于：
  - 将本项目或其衍生版本直接/间接用于售卖、付费下载、会员制分发或二次打包盈利；
  - 将本项目用于搭建商业 API 转售、代抢占/代部署收费服务或任何企业/组织的商业运营用途；
  - 移除或篡改版权声明与非商用许可协议。
- 🚫 **严禁违法违规用途**：**严禁将本项目及所部署模型用于任何违法、违规或危害安全的场景**，包括但不限于：
  - 违反中华人民共和国法律法规及使用者所在国家/地区法律法规的任何活动；
  - 网络攻击、未授权访问、恶意批量薅羊毛/欺诈性滥用算力资源，或违反第三方平台（如 Google Colab 等）服务条款（ToS）的违规行为；
  - 生成、存储、传播违法违规、侵权诈骗、暴力恐怖、色情低俗、危害国家安全或损害公共利益的内容。

**合规与免责声明**：
1. 本项目仅用于自动化运维与分布式推理架构的**个人学习与技术研究**；
2. 任何违反上述「禁止商用」或「禁止违法违规用途」条款的行为，**本项目对其授予的使用许可将自动终止**；
3. 本软件按“现状（AS IS）”提供，不作任何明示或暗示的担保；因使用者违法违规使用、不当配置或违反第三方平台规则所引发的一切账号受限、费用消耗、数据损失及法律责任，均由使用者自行独立承担，作者不承担任何连带或法律责任。
