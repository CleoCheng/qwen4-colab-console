# 全部可配置项完整说明 (Configuration Reference)

本应用的所有本地运行配置均保存在单一 JSON 配置文件 `colab_config.json` 中，并可在桌面控制台 **「参数与调优配置」** 页面可视化修改并自动同步。

## 配置文件与数据存放路径

| 运行方式 | 数据目录 | 配置文件路径 | 升级是否保留数据 |
|---|---|---|---|
| **Windows 安装版 (`.exe`)** | `%LOCALAPPDATA%\Qwen4Console` | `%LOCALAPPDATA%\Qwen4Console\keepalive\colab_config.json` | **完全保留** |
| **绿色便携版 (`.zip`)** | `<解压目录>\data` | `<解压目录>\data\keepalive\colab_config.json` | 解压覆盖程序文件即可保留 |
| **源码运行** | `<仓库根目录>` | `<仓库根目录>\keepalive\colab_config.json` | `git pull` 不影响（已列入 `.gitignore`） |

> 也可通过环境变量 `QWEN4_DATA_DIR` 覆盖数据目录位置。

---

## 一、`colab_config.json` 顶层配置项

| 配置键 | 类型 | 默认值 | 必填 | 详细说明 |
|---|---|---|---|---|
| `gateway_enabled` | `bool` | `false`（安装版初始） | 否 | **是否启用多节点 VPS 负载均衡网关**。`false` = 单机直连模式（免 VPS，部署后通过 Cloudflare Quick Tunnel 暴露公网 API，节点卡片直接展示可复制）；`true` = 多节点负载均衡模式（需要填写下方 `sg_*` 项并放入 SSH 隧道私钥）。 |
| `session` | `string` | `""` | 否 | 目标 Colab 会话名。**推荐留空**，留空时自动跟随抢占器生成的 `state/success.json`（重建实例后自动跟进新会话）。 |
| `colab_exe` | `string` | `""` | 否 | `colab.exe` / `colab` 可执行文件完整路径。留空时自动按 `~/.local/bin/colab(.exe)` → 系统 `PATH` 查找。 |
| `colab_account` | `string` | `""` | 否 | 节点所属 Google 账号显示覆写。**推荐留空**（自动读取当前 `colab` 登录账号邮箱，并在界面默认脱敏显示，支持一键显隐）。 |
| `node_label` | `string` | `""` | 否 | 本机节点自定义备注名（如 `win-g4` / `seoul-g4`），便于多机部署时快速区分。 |
| `colab_auth` | `string` | `"oauth2"` | 否 | 传给 `colab --auth` 的认证方式（`oauth2` / `api`）。 |
| `provisioner_dir` | `string` | 自动定位 | 否 | 抢占与部署脚本及 `state/`、`keys/` 所在目录。安装版自动初始化为 `%LOCALAPPDATA%\Qwen4Console\provisioner`。 |
| `model` | `string` | `"Qwen4-35B-A3B-Uncensored"` | 否 | `llama-server --alias` 对外暴露的模型名（OpenAI / Anthropic 请求里的 `model` 字段）。 |
| `api_key` | `string` | `""` | 否 | **自定义固定 API Key**（例如 `sk-qwen4-你的随机串`）。多节点网关模式需与 VPS 网关的 `gateway_api_keys` 保持一致；单机模式可留空（部署时自动生成随机 Key 并显示在节点卡片中可复制）。 |
| `colab_proxy` | `string` | `"auto"` | 否 | 访问 Google Colab API 时使用的代理策略：<br>• `"auto"`（推荐）：优先自动检测系统代理（如 Clash Verge / v2rayN）→ 其次尝试直连 → 最后回退到 `vps_proxy_url`；<br>• 显式代理 URL（如 `"http://127.0.0.1:7890"`）：强制走该代理；<br>• 空字符串 `""`：强制直连。 |
| `vps_proxy_url` | `string` | `""` | 否 | 当 `colab_proxy="auto"` 且无系统代理、无法直连 Google 时的备用 HTTP 代理（如 VPS 自建 tinyproxy `http://YOUR_VPS_IP:3128`）。不需要可留空。 |
| `min_interval` | `int` | `300` | 否 | 保活巡检随机间隔下限（秒），允许范围 `60 ~ 3600`。 |
| `max_interval` | `int` | `480` | 否 | 保活巡检随机间隔上限（秒），允许范围 `60 ~ 3600`。 |
| `idle_restart_rounds` | `int` | `3` | 否 | 挂接保活流后，若远端 Jupyter 内核连续 N 轮仍为 `IDLE`（说明内核通道卡死），自动执行 `colab restart-kernel` 自愈并重挂。设为 `0` 关闭自愈。 |
| `keepalive_stream_cmd` | `string` | 内置 30s 心跳 + `tail -F` | 否 | 保活流执行的远端 Jupyter cell 命令。默认每 30 秒输出一条轻量时间戳心跳并跟踪 `/content/llama-server.log`，防止代理空闲断开和 Colab 25 分钟空闲回收。 |
| `update_repo` | `string` | `"CleoCheng/qwen4-colab-console"` | 否 | 应用内「检查更新」查询的 GitHub 仓库（格式 `owner/repo`）。如果你 Fork 了本项目自行发版，改为你自己的仓库名即可。 |
| `github_token` | `string` | `""` | 否 | 可选 GitHub Personal Access Token。**公开仓库无需填写**；若你将 `update_repo` 改为私有仓库，可填入具备 `Contents: Read-only` 权限的 Token 以启用自动更新。 |

---

## 二、多节点负载均衡网关配置项（仅 `gateway_enabled = true` 时需要）

> 当 `gateway_enabled = false`（单机直连模式）时，以下全部可留空，不影响抢占、部署、保活与 API 复制。

| 配置键 | 类型 | 示例值 | 说明 |
|---|---|---|---|
| `sg_fixed_url` | `string` | `"https://your-domain.example/qwen"` | VPS Nginx 对外暴露的固定 HTTPS 网关根路径（不带末尾 `/v1`）。 |
| `sg_openai_base_url` | `string` | `"https://your-domain.example/qwen/v1"` | OpenAI 兼容入口，保存时若留空会自动由 `sg_fixed_url + "/v1"` 补全。 |
| `sg_tunnel_host` | `string` | `"YOUR_VPS_IP"` | VPS 公网 IP 或 SSH 域名。 |
| `sg_tunnel_user` | `string` | `"colabtun"` | VPS 上仅允许反向端口转发的低权限 SSH 用户名。 |
| `sg_tunnel_port` | `int` | `18080` | 优先尝试绑定的远端回连端口（若已被其他节点占用会自动切到下方端口池）。 |
| `sg_tunnel_port_pool` | `string` | `"18100-18199"` | 多台 GPU 节点共享的动态反向隧道端口池，支持最多 100 台服务器同时在线。 |
| `local_port` | `int` | `18080` | Colab 容器内部 `llama-server` 监听端口。 |

**对应密钥文件位置**（控制台配置页点击「打开密钥目录」即可直达）：
- `keys/colab_sg_tunnel_ed25519`：回连 VPS `colabtun` 用户的 SSH 私钥
- `keys/sg_known_hosts`：VPS SSH 公钥指纹（防止中间人劫持，可用 `ssh-keyscan -t ed25519 YOUR_VPS_IP > sg_known_hosts` 生成）

---

## 三、`provision` 抢占与流水线子项

| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `provision.gpus` | `string` | `"G4, H100"` | 目标 GPU 型号列表（逗号分隔）。每次启动抢占前会自动调用 `colab new --help` 解析服务端最新支持列表。 |
| `provision.gpu_rounds` | `object` | `{"G4": 1, "H100": 0}` | 每种 GPU 每轮连续尝试次数。设为 `0` 表示本轮跳过该型号（例如仅抢 96GB `G4` 时设为 `{"G4": 1, "H100": 0}`；若 `G4` 抢 2 次再试 1 次 `H100` 则设为 `{"G4": 2, "H100": 1}`）。 |
| `provision.session_prefix` | `string` | `"auto"` | 创建 Colab 会话名的前缀（如 `auto` + `g4` → `auto-g4`）。 |
| `provision.min_timeout` | `int` | `120` | 单次 `colab new` 请求最小超时（秒），范围 `30 ~ 600`。 |
| `provision.max_timeout` | `int` | `180` | 单次 `colab new` 请求最大超时（秒），每次在 `[min, max]` 间随机抖动防风控。 |
| `provision.max_attempts` | `int` | `0` | 最大重试次数，`0` 表示无限重试直到抢到或手动停止。 |
| `provision.high_mem` | `bool` | `false` | 是否附加 `--high-mem` 请求高内存运行时（G4/H100 默认自带高内存，一般保持 `false`）。 |
| `provision.auth` | `string` | `"oauth2"` | 抢占器使用的认证方式。 |
| `provision.auto_deploy` | `bool` | `true` | **抢占成功后是否自动执行无头模型部署**。开启后全自动编译、下载权重并拉起服务。 |
| `provision.auto_keepalive` | `bool` | `true` | **部署完成后是否自动启动持久保活循环并注册守护任务**。 |
| `provision.sync_ccswitch` | `bool` | `true` | 若本机存在 `~/.cc-switch/cc-switch.db`，部署完成后自动备份并同步 Claude Code / Codex 配置。 |

---

## 四、`deploy` 模型与防 KV 溢出调优子项

这些参数会在部署 `deploy_qwen4.py` 时自动同步至 Colab `/content/config.json` 并生效：

| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `deploy.quant` | `string` | `"auto"` | 权重精度：`auto`（≥75GB 显存选 `Q8_0`，≥55GB 选 `Q6_K`，否则 `Q4_K_M`）或显式指定 `Q8_0` / `Q6_K` / `Q4_K_M`。 |
| `deploy.kv_type` | `string` | `"q8_0"` | KV Cache 量化精度（`q8_0` / `auto` / `f16` / `bf16`）。**强烈推荐 `q8_0`**，显存占用相比 `f16` 减半，使 96GB G4 可开满 `768K` 上下文池。 |
| `deploy.ctx_size` | `int` | `0` | `llama-server --ctx-size` 总上下文池大小。`0` = 按显存自动选最大可启动档位（96GB G4 自动选 `786432` = `768K`；80GB H100 自动选 `524288` = `512K`）。 |
| `deploy.ctx_per_slot` | `int` | `262144` | 单个并发槽位的上下文上限（默认 `262144` = `256K`）。 |
| `deploy.parallel` | `int` | `3` | 并发推理槽位数（96GB G4 推荐 `3`，80GB H100 推荐 `2`）。 |
| `deploy.safe_kv_pool` | `bool` | `true` | **防共享 KV 池雪崩开关**。开启时强制 `parallel × ctx_per_slot ≤ ctx_size`，避免多会话同时满载触发 `Context size has been exceeded` 连锁报错。 |
| `deploy.codex_auto_compact_limit` | `int` | `131072` | 同步给 Codex / CC Switch 的自动压缩阈值（推荐 `131072` = `128K`），防止超长对话不断滚雪球。 |
| `deploy.enable_vision` | `bool` | `true` | 是否加载视觉编码器 (`mmproj-Qwen4-35B-A3B-Uncensored-BF16.gguf`)。 |
| `deploy.enable_mtp` | `bool` | `true` | 是否启用 MTP 投机解码加速模型 (`mtp-Qwen4-35B-A3B-Uncensored-Q8_0.gguf`)。 |
| `deploy.enable_tunnel` | `bool` | `true` | 是否启动 Cloudflare Quick Tunnel（单机模式下必须为 `true`；集群模式下开启可同时保留独立直连备用地址）。 |
| `deploy.gpu_ple` | `string` | `"auto"` | 是否将 `per_layer_token_embd` 常驻 GPU 显存（`auto` 在 ≥90GB 显存自动开启，OOM 时自动回退）。 |
| `deploy.cache_ram_mib` | `int` | `0` | 主机内存前缀 KV 缓存上限（MiB），`0` = 自动（≥120GB 内存默认开 `65536` MiB = 64GB）。 |
| `deploy.reasoning` | `string` | `"on"` | 思考模式默认采样参数（`on` = `temp=1.0, top_p=0.95`；`off` = `temp=0.7, top_p=0.8`）。 |

---

## 五、VPS 负载均衡网关配置 (`dreammeet-gateway/config.json`)

| 配置键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `listen_host` | `string` | `"127.0.0.1"` | 网关监听地址（由 Nginx 反代，仅监听本机回环）。 |
| `listen_port` | `int` | `18000` | 网关监听端口。 |
| `discovery_mode` | `string` | `"auto"` | 后端发现模式：`auto`（Linux 下读取 `/proc/net/tcp` O(1) 发现活跃 SSH 隧道，其他平台用主动探测）。 |
| `legacy_ports` | `int[]` | `[18080]` | 兼容旧单机回连端口列表。 |
| `port_pool_start` / `port_pool_end` | `int` | `18100` / `18199` | 动态隧道端口池范围。 |
| `static_backends` | `string[]` | `[]` | 可选静态后端列表（如 `["http://10.0.0.8:8000"]`），可直接纳管局域网 vLLM / Ollama / llama-server。 |
| `gateway_api_keys` | `string[]` | `[]` | 网关对外校验的客户端 API Key 列表。为空则透传客户端鉴权。 |
| `backend_api_keys` | `string[]` | `[]` | 网关探活与转发后端时尝试的后端 API Key 列表（自动兼容无密钥的 Ollama 与带密钥的 llama-server）。 |
| `status_require_auth` | `bool` | `true` | `GET /_gateway/status` 是否要求校验 `gateway_api_keys`。 |
| `meta_state_file` | `string` | `"/var/lib/dreammeet-gateway/node_meta.json"` | 节点硬件信息与真实启动时间持久化路径，重启网关后不丢失各节点硬件规格与累计运行时长。 |
| `probe_interval_s` | `float` | `5.0` | 后台探活周期（秒）。 |
| `unhealthy_threshold` | `int` | `2` | 连续探活失败多少次标记为 `DOWN`。 |
| `affinity_ttl_s` | `float` | `1800.0` | 对话前缀缓存亲和粘性有效期（秒），尽量将同一长对话发往同一台有 RAM KV 缓存的节点。 |
| `affinity_overflow_delta` | `float` | `0.5` | 当粘性节点负载显著高于其他空闲节点（差值超过此阈值或槽位满载）时自动溢出到空闲节点。 |
| `max_failover_attempts` | `int` | `2` | 流开始前遇上游 `502/503/504` 或断连时的自动无缝故障切换次数。 |
| `read_timeout_s` | `float` | `600.0` | 上游流式推理单次读超时（秒），适配超长 200K prefill 与深度思考。 |
