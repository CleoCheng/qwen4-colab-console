# Qwen4 GPU 算力控制台 (Qwen4 Colab Console)

一站式 **Google Colab GPU 自动抢占 + Qwen4-35B-A3B 无头优化部署 + 持久防回收保活 + 可选多节点负载均衡网关** Windows 桌面控制台与运维套件。

> **零门槛双模式**：
> - **单机直连模式（默认，免 VPS）**：只需一个 Google Colab 账号，无需任何自建服务器！抢占并部署完成后自动拉起 Cloudflare Quick Tunnel，在控制台节点卡片中直接复制 **OpenAI API / Anthropic API / API Key / 模型名** 即可接入 Codex、Claude Code、CherryStudio、Cursor 等客户端。
> - **多节点负载均衡模式（可选，搭配 VPS）**：支持任意多台 Colab / AutoDL / RunPod / Linux GPU 节点通过 SSH 反向隧道端口池回连同一台 VPS，自动聚合为单一固定域名入口，按 KV 槽位负载与对话前缀亲和路由，并实时上报各节点硬件规格与实际运行时间。

---

## 核心特性

1. **可视化业务流水线桌面应用**
   - 4 阶段实时状态总览：**抢占 GPU → 无头编译与防 KV 溢出部署 → 公网直连 / 负载均衡入池 → 持久保活与守护**。
   - **关闭窗口不影响后台**：所有抢占、部署、保活、心跳流进程完全独立运行，随时关闭/重开桌面端不中断服务。
2. **节点硬件配置、运行时间与 API 一键复制**
   - 实时展示每个节点的 **GPU 型号与显存占用、CPU 型号与核数、系统内存 (RAM)、磁盘可用空间、量化/KV/上下文/MTP/Vision 参数、实时 KV 槽位占用与实际运行时长**。
   - 每个节点卡片内置 **OpenAI Base URL、Anthropic Base URL、节点直连隧道 URL、模型名、可显隐 API Key** 一键复制按钮。
3. **防 KV 池溢出与防空闲回收调优**
   - 96GB G4 实例默认启用 `Q8_0` + `q8_0` KV 量化 + `768K` 统一上下文池 + `parallel=3` + `safe_kv_pool`（强制 `3 × 256K = 768K` 防多会话雪崩）+ `64GB` 内存前缀缓存 + `MTP` 投机解码 + `Vision` 视觉编码器。
   - v2.9 持久保活：30s 轻量心跳防代理空闲踢断 + 远端 Jupyter `/api/kernels/<id>` 真实核验 + `conns=0` 孤儿 cell 自动中断重挂 + Windows 用户级计划任务每 2 分钟无黑窗自动守护（仅在手动点击「停止保活」写入 `.STOP` 时暂停）。
4. **Windows 安装版 + 应用内自动检查更新与升级**
   - 通过 GitHub Releases 自动构建 **Windows 安装版 (`Qwen4Console-Setup-vX.Y.Z.exe`)** 与 **绿色便携版 (`Qwen4Console-Portable-vX.Y.Z-win64.zip`)**。
   - **升级绝不覆盖用户数据**：程序安装在 `%LOCALAPPDATA%\Programs\Qwen4Console`，所有个人配置、API Key、SSH 隧道密钥与日志独立存放在 `%LOCALAPPDATA%\Qwen4Console`。
   - 应用右上角点击 **「检查更新」** 即可检测 GitHub Releases 新版本、展示更新说明、下载并校验 `SHA256SUMS.txt` 后静默完成升级。

---

## 快速开始（Windows 安装版，推荐）

### 1. 前置准备：安装并登录 `google-colab-cli`

本控制台调用官方 `google-colab-cli` 与 Google Colab 交互（支持任意已开通 Colab Pro / Pro+ / Pay-as-you-go 的账号）：

```powershell
# 推荐使用 uv 或 pipx / venv 安装 google-colab-cli
pip install google-colab-cli
# 登录你的 Google Colab 账号（国内环境请开启系统代理后执行）
colab login
# 验证登录正常
colab sessions
```

> 默认会自动探测 `~/.local/bin/colab.exe` 或 `PATH` 中的 `colab.exe`；若安装在自定义虚拟环境，在控制台 **「参数与调优配置」→「Colab CLI 路径」** 填入 `colab.exe` 完整路径即可。

### 2. 下载并安装控制台

1. 前往本仓库 [Releases 页面](https://github.com/CleoCheng/qwen4-colab-console/releases/latest) 下载：
   - **安装版（推荐）**：`Qwen4Console-Setup-vX.Y.Z.exe`（无需管理员权限，支持后续应用内自动升级）
   - **便携版**：`Qwen4Console-Portable-vX.Y.Z-win64.zip`（解压后数据保存在同目录 `data/` 下）
2. 安装完成后启动 **Qwen4 GPU 算力控制台**。

### 3. 单机直连模式（免 VPS，开箱即用）

新安装默认即为 **单机直连模式 (`gateway_enabled = false`)**：

1. 进入 **「参数与调优配置」**：
   - 确认 **「启用多节点 VPS 负载均衡网关」** 保持关闭；
   - 可按需调整目标 GPU（默认 `G4`，可在 `G4 / H100` 间配置每轮连抢次数）与代理模式（默认 `auto`，自动识别系统代理）；
   - 点击 **「保存并同步配置」**。
2. 回到 **「总览与业务流水线」**，点击 **「▶ 启动全自动抢占」**：
   - 自动轮询抢占 GPU → 自动无头编译并部署 `llama-server` + Cloudflare Quick Tunnel → 自动启动持久保活与守护。
3. 部署完成后，在 **「节点配置与 API 接入」** 卡片中即可看到实例的 **GPU / CPU / 内存 / 实际运行时长**，并一键复制 **OpenAI API / Anthropic API / API Key / 模型名**！

### 4. 多节点负载均衡模式（可选，有 VPS 时开启）

如果你希望将 **2 台及以上** Colab 实例（或其他 Linux GPU 机器）聚合到同一个固定 HTTPS 域名入口，享受自动负载均衡、前缀缓存亲和、故障自动切换：

1. 按 [docs/VPS_GATEWAY.md](docs/VPS_GATEWAY.md) 在一台 Debian / Ubuntu VPS 上一键部署 `dreammeet-gateway`。
2. 在控制台 **「参数与调优配置」** 中：
   - 勾选 **「启用多节点 VPS 负载均衡网关」**；
   - 填写你的网关公开入口（如 `https://your-domain.example/qwen`）、VPS IP、端口池（默认 `18100-18199`）与统一 `api_key`；
   - 点击 **「打开密钥目录」**，将你的 `colab_sg_tunnel_ed25519` 私钥与 `sg_known_hosts` 放入其中；
   - 点击 **「保存并同步配置」** 即可。

---

## 从源码运行

```powershell
git clone https://github.com/CleoCheng/qwen4-colab-console.git
cd qwen4-colab-console
python -m pip install -r requirements.txt

# 准备配置（单机/网关模式均可直接在 UI 中编辑）
Copy-Item keepalive\colab_config.example.json keepalive\colab_config.json

# 启动桌面控制台
python app\desktop_app.py
# 或以浏览器模式启动：
python app\desktop_app.py --web
```

运行自动化测试与防泄漏自检：

```powershell
python scripts\leak_check.py
pytest -v dreammeet-gateway/tests/test_gateway.py app/tests/test_app_backend.py
```

---

## 目录结构

```text
qwen4-colab-console/
├── app/                     # 桌面控制台（纯标准库本地 HTTP API + 前端 UI + 自动更新器）
│   ├── version.py           # 应用版本号与默认 GitHub Release 仓库
│   ├── paths.py             # 源码模式 / 安装版数据目录隔离解析器
│   ├── updater.py           # GitHub Releases 检测、SHA-256 校验与静默升级
│   ├── backend.py           # 状态聚合器（双模式支持 + 节点硬件/凭证组装）
│   ├── server.py            # 127.0.0.1 本地 API 服务（X-App-Token CSRF 防护）
│   ├── desktop_app.py       # 桌面窗口与 --worker 子进程统一入口
│   └── ui/                  # 深色主题 WebView2 前端界面
├── keepalive/               # Colab 抢占流水线包装与 v2.9 持久保活守护
├── colab-gpu-provisioner/   # Colab GPU 抢占器、无头部署、隧道脚本、CC Switch 同步、Linux 自动化脚本
├── dreammeet-gateway/       # 可选 VPS 多模型负载均衡网关（零依赖 Python 3 + BBR + 硬件遥测）
├── packaging/               # PyInstaller .spec、Inno Setup .iss、Windows 一键打包脚本
├── docs/
│   ├── CONFIGURATION.md     # 全部可配置项完整手册
│   └── VPS_GATEWAY.md       # 可选 VPS 负载均衡网关部署指南
└── .github/workflows/       # CI 测试防泄漏 + tag 自动构建 Windows 安装包并发布 Release
```

---

## 如何发版与触发应用内自动升级

本项目已内置 `.github/workflows/release.yml` 自动化发版流水线：

1. 修改 [`app/version.py`](app/version.py) 中的 `APP_VERSION`（例如从 `"1.0.0"` 改为 `"1.1.0"`）；
2. 提交并打上对应版本 tag 推送至 GitHub：
   ```bash
   git commit -am "chore: release v1.1.0"
   git tag v1.1.0
   git push origin main --tags
   ```
3. GitHub Actions 自动执行全量 `pytest` + 脱敏防泄漏检查 → 在 `windows-latest` 上编译 `Qwen4Console-Setup-v1.1.0.exe` + `Qwen4Console-Portable-v1.1.0-win64.zip` + `SHA256SUMS.txt` → 自动创建 GitHub Release；
4. 所有已安装用户在桌面控制台右上角点击 **「检查更新」** 即可一键升级到 `v1.1.0`。

---

## 详细文档

- 全部可配置项说明：[docs/CONFIGURATION.md](docs/CONFIGURATION.md)
- 可选 VPS 多节点负载均衡网关部署：[docs/VPS_GATEWAY.md](docs/VPS_GATEWAY.md)
