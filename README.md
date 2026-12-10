# Qwen4 GPU 算力控制台 (Qwen4 Colab Console)

<p>
  <a href="https://github.com/CleoCheng/qwen4-colab-console/releases/latest">
    <img src="https://img.shields.io/github/v/release/CleoCheng/qwen4-colab-console?style=flat-square&color=38bdf8" alt="Latest Release" />
  </a>
  <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11%20%7C%20Linux-6366f1?style=flat-square" alt="Platform" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square" alt="Python" />
  <a href="./LICENSE">
    <img src="https://img.shields.io/badge/License-PolyForm%20Noncommercial%201.0.0-f59e0b?style=flat-square" alt="Noncommercial License" />
  </a>
</p>

> ⚠️ **授权与合规声明**：本项目采用 **PolyForm Noncommercial License 1.0.0 + 附加合规条款** 发布，**仅限个人学习、技术研究与非商业用途；严禁任何形式的商业使用、转售收费，严禁用于任何违法违规、恶意滥用或违反第三方平台服务条款的场景**。详见底部 [许可协议与免责声明](#许可协议与免责声明)。

一站式 **Google Colab 多账号 GPU 并行抢占 + Qwen4-35B-A3B 无头优化部署 + 持久防回收保活 + 可选多节点负载均衡网关** 桌面运维控制台。

---

## 两种运行模式（按需选择）

| 维度 | 单机直连模式（默认，免 VPS） | 多节点负载均衡模式（可选，需 1 台 VPS） |
|---|---|---|
| **所需资源** | 仅需 Google Colab 账号，**零服务器成本** | Google Colab 账号 + 1 台 Debian/Ubuntu VPS |
| **公网访问** | 部署后自动拉起 Cloudflare Quick Tunnel | 所有节点经 SSH 反向隧道端口池汇入统一 HTTPS 域名 |
| **多机扩容** | 每账号独立直连地址 | 任意多台 Colab / Linux GPU 自动聚合、按 KV 槽位负载均衡与故障切换 |
| **适用场景** | 个人开箱即用、快速体验 | 长期高频使用 Codex / Claude Code、多节点高可用与固定入口 |

---

## 系统架构与自动化流水线

```mermaid
flowchart LR
  UI["Qwen4 桌面控制台<br/>(多账号池 / 进度监控 / 自动升级)"]
  A1["Google 账号 #1<br/>(隔离凭证 & 会话)"]
  A2["Google 账号 #N<br/>(并行抢占 & 独立保活)"]
  VM1["Colab GPU 实例 #1<br/>(llama-server Q8_0 + 768K KV)"]
  VMN["Colab GPU 实例 #N<br/>(llama-server Q8_0 + 768K KV)"]
  CF["Cloudflare Quick Tunnel<br/>(单机直连，免 VPS)"]
  GW["可选 VPS 负载均衡网关<br/>(固定域名 / KV 亲和 / 故障切换)"]
  CLI["客户端接入<br/>(Codex / Claude Code / Cursor)"]

  UI --> A1 & A2
  A1 --> VM1
  A2 --> VMN
  VM1 -. 单机模式 .-> CF --> CLI
  VM1 & VMN -- "多节点模式 (SSH 反向隧道)" --> GW --> CLI
```

---

## 核心特性

- **多账号授权池 & 跨设备复用令牌**
  - 单机支持绑定任意多个 Google Colab 账号，每个账号拥有完全隔离的 ADC 凭证、会话目录、日志与保活进程，互不干扰。
  - 控制台内置 **一键生成 OAuth2 授权链接 → 粘贴授权码直接绑定**，并支持导出 **跨设备复用令牌 (`qwen4-auth-v1:...`)**，粘贴到其他电脑免登录导入。
  - 支持单账号独立或全池智能批量操作（`抢占空闲` / `停抢` / `保活在线`），自动跳过已在线或部署中的账号。
- **全流程可视化与实时部署进度**
  - 4 阶段状态机：**抢占 GPU → 无头编译与部署 → 接入公网/网关 → 持久保活与守护**，所有按钮严格随状态自动切换与防误触。
  - 部署期间实时解析远端 `deploy.log`，以动态进度条展示编译 `llama.cpp`、Hugging Face 权重下载百分比、显存加载与接口自检进度。
  - **关闭窗口不中断后台**：所有抢占、部署、保活与心跳流均独立后台运行。
- **硬件仪表盘、实时积分与隐私脱敏**
  - 节点卡片以 **图标 + 分级进度条** 直观展示 **显存 (VRAM)、CPU 占用、系统内存 (RAM)、磁盘占用、KV 槽位、实际运行时长**。
  - 实时查询并高亮展示每个账号的 **剩余积分 (CU)**、消耗速率 (`CU/h`) 与预计可用时长。
  - 顶部一键 **🔒 脱敏开关**（默认开启），自动隐藏邮箱与 API Key，并支持单项显隐与一键复制。
- **防 KV 池溢出调优 & v2.10 持久保活守护**
  - 96GB G4 默认开启 `Q8_0` + `q8_0` KV 量化 + `768K` 统一上下文池 + `safe_kv_pool` (`3 × 256K`) + `64GB` 内存前缀缓存 + `MTP` 加速 + `Vision` 视觉。
  - v2.10 保活机制：30s 原生 Python 心跳流防断连 + 远端 Jupyter 内核真实 `conns` 核验 + 幽灵 `conns=1` 自愈 + Windows 计划任务每 2 分钟无黑窗自动守护（仅手动停保活时暂停）。
- **无痛升级（不覆盖个人数据）**
  - 提供 Windows 安装版（免管理员权限）与绿色便携版，应用右上角点 **「检查更新」** 即可自动校验 `SHA256SUMS.txt` 并静默升级。
  - 程序与数据严格分离：配置、凭证、密钥与日志全部存在 `%LOCALAPPDATA%\Qwen4Console`，升级绝不丢失配置。

---

## 5 分钟快速上手（Windows 安装版）

### 第 1 步：安装前置依赖 `google-colab-cli`

```powershell
pip install google-colab-cli
```

> 控制台会自动探测 `PATH` 与 `~/.local/bin/colab.exe`；若安装在独立虚拟环境中，启动后在 **「参数与调优配置」→「Colab CLI 路径」** 填入 `colab.exe` 完整路径即可。

### 第 2 步：下载并安装控制台

1. 前往 [Releases 页面](https://github.com/CleoCheng/qwen4-colab-console/releases/latest) 下载：
   - **安装版（推荐）**：`Qwen4Console-Setup-vX.Y.Z.exe`（支持应用内一键自动升级）
   - **便携版**：`Qwen4Console-Portable-vX.Y.Z-win64.zip`（数据存放在解压目录 `data/` 下）
2. 安装并启动 **Qwen4 GPU 算力控制台**。

### 第 3 步：绑定 Google 账号并开始抢占

1. 点击右上角 **「+ 绑定账号 / 导入令牌」**：
   - **首次绑定**：点击「在默认浏览器打开」完成 Google 授权，将页面给出的 `4/0A...` 授权码粘贴进绑定框即可；
   - **多设备复用**：在已绑定设备上点 **「📋 跨设备令牌」** 复制，直接粘贴到另一台电脑的同一个绑定框即可免登录导入。
2. 点击账号卡片上的 **「▶ 抢占」**（或多账号顶部 **「▶ 抢占空闲」**）：
   - 抢占成功后会自动触发无头编译、权重下载、启动模型与持久保活，卡片会实时展示每步进度与耗时。
3. 部署完成后，在 **「在线节点硬件与 API 接入」** 一键复制 **OpenAI API / Anthropic API / API Key / 模型名** 填入客户端即可使用。

> **需要多节点固定入口？** 按 [docs/VPS_GATEWAY.md](docs/VPS_GATEWAY.md) 部署网关后，在控制台 **「参数与调优配置」** 开启 **「启用多节点 VPS 负载均衡网关」** 并填入网关域名、VPS IP 与 SSH 隧道私钥即可自动聚合多台实例。

---

## 客户端接入对照

| 客户端 | 协议类型 | Base URL | Model |
|---|---|---|---|
| **Codex / Cursor / CherryStudio / OpenAI SDK** | OpenAI 兼容 | 节点卡片复制 `OpenAI API`（以 `/v1` 结尾） | `Qwen4-35B-A3B-Uncensored` |
| **Claude Code / Anthropic SDK** | Anthropic 兼容 | 节点卡片复制 `Anthropic API`（不带 `/v1`） | `Qwen4-35B-A3B-Uncensored` |

> 若本机安装了 [CC Switch](https://github.com/farion1231/cc-switch)，开启配置中的 `sync_ccswitch` 后会在部署完成时自动备份并同步 Claude Code 与 Codex 配置。

---

## 从源码运行与测试

```powershell
git clone https://github.com/CleoCheng/qwen4-colab-console.git
cd qwen4-colab-console
python -m pip install -r requirements.txt

# 启动桌面控制台
python app\desktop_app.py
# 或浏览器模式启动
python app\desktop_app.py --web
```

运行自动化测试与零泄漏安全检查：

```powershell
python -m pip install -r requirements-dev.txt
python scripts\leak_check.py
pytest -v
```

---

## 目录结构

```text
qwen4-colab-console/
├── app/                     # 桌面控制台（纯标准库 HTTP API + 多账号池 + 自动更新 + WebView2 前端）
│   ├── accounts.py          # 多账号隔离凭证管理、并行抢占/部署进度解析与智能批量调度
│   ├── backend.py           # 状态聚合器（单机/网关双模式 + 积分回填 + 硬件遥测）
│   ├── desktop_app.py       # 桌面窗口与无弹窗 --worker 后台子进程统一入口
│   ├── paths.py             # 源码模式 / 安装版数据目录隔离与脚本 LF 规范化
│   ├── server.py            # 127.0.0.1 本地 API 服务（X-App-Token CSRF 防护）
│   ├── updater.py           # GitHub Releases 版本检测、SHA-256 校验与静默升级
│   └── ui/                  # 深色主题前端界面（index.html / app.js / styles.css）
├── keepalive/               # Colab 流水线调度与 v2.10 持久保活守护
├── colab-gpu-provisioner/   # GPU 抢占器、无头部署、反向隧道脚本、CC Switch 同步及 Linux 无人值守脚本
├── dreammeet-gateway/       # 可选 VPS 多节点负载均衡网关（零依赖 Python 3 + BBR + 硬件/积分遥测）
├── packaging/               # PyInstaller .spec、Inno Setup .iss、Windows 打包与发版说明脚本
├── scripts/leak_check.py    # 自动化防泄漏安检（CI 强制拦截密钥/IP/邮箱/个人配置）
├── docs/
│   ├── CONFIGURATION.md     # 全部可配置项完整手册
│   └── VPS_GATEWAY.md       # 可选 VPS 多节点负载均衡网关部署指南
├── LICENSE                  # PolyForm Noncommercial License 1.0.0（禁止商用）
└── NOTICE                   # 版权与非商业用途声明
```

---

## 详细文档

- 全部可配置项说明：[docs/CONFIGURATION.md](docs/CONFIGURATION.md)
- 可选 VPS 多节点负载均衡网关部署：[docs/VPS_GATEWAY.md](docs/VPS_GATEWAY.md)
- 版本发布历史：[GitHub Releases](https://github.com/CleoCheng/qwen4-colab-console/releases)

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
