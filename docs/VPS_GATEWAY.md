# 可选：VPS 多节点负载均衡网关部署指南

> 如果你只需要单台 Colab GPU，**完全可以跳过本文档**！在控制台设置中关闭「启用多节点 VPS 负载均衡网关」，即可使用免 VPS 的单机直连模式。

当你拥有 **多台 Colab 账号** 或 **多台 Linux GPU 服务器（AutoDL / RunPod / Vast.ai / 本地显卡主机）**，希望统一收敛到同一个固定 HTTPS 域名并具备自动负载均衡、前缀缓存亲和、硬件遥测与故障切换时，可按以下步骤部署 `dreammeet-gateway`。

---

## 架构概览

```text
客户端 (Codex / Claude Code / CherryStudio / Cursor)
        │  HTTPS (单一固定入口 https://your-domain.example/qwen)
        ▼
  VPS Nginx (TLS + gzip off + 300s 超时 + TCP BBR)
        │  127.0.0.1:18000
        ▼
  dreammeet-gateway (纯 Python 3 标准库 · 零外部依赖)
   ├── 自动发现 /proc/net/tcp 隧道端口 (18080 + 18100~18199)
   ├── 接收各节点 POST /_gateway/node_meta (GPU/显存/CPU/内存/真实运行时间)
   ├── 前缀缓存亲和路由 + 最小槽位负载 + 流前自动故障切换
   ├── 127.0.0.1:18100 ◀── SSH 反向隧道 ── Colab G4 节点 #1
   ├── 127.0.0.1:18101 ◀── SSH 反向隧道 ── Colab G4 节点 #2
   └── 127.0.0.1:18102 ◀── SSH 反向隧道 ── AutoDL / Linux GPU 节点 #3 (vLLM / Ollama / llama-server)
```

---

## 第 1 步：在 VPS 上创建受限隧道用户与密钥

登录一台 Debian 12 / Ubuntu 22.04+ VPS（1C1G 即可，建议靠近用户所在地区）：

```bash
# 1. 创建无登录 shell 的专用反向隧道用户
sudo useradd -m -s /usr/sbin/nologin colabtun

# 2. 生成一对专用 ed25519 SSH 密钥（在任意一台机器执行即可）
ssh-keygen -t ed25519 -N "" -C "qwen4-tunnel" -f colab_sg_tunnel_ed25519

# 3. 将公钥写入 VPS 的 /home/colabtun/.ssh/authorized_keys（强制仅允许回环端口转发）
sudo mkdir -p /home/colabtun/.ssh
echo 'no-pty,no-agent-forwarding,no-X11-forwarding,permitlisten="127.0.0.1:*" '"$(cat colab_sg_tunnel_ed25519.pub)" \
  | sudo tee /home/colabtun/.ssh/authorized_keys >/dev/null
sudo chown -R colabtun:colabtun /home/colabtun/.ssh
sudo chmod 700 /home/colabtun/.ssh
sudo chmod 600 /home/colabtun/.ssh/authorized_keys

# 4. 导出 VPS 主机指纹（放到客户端 keys/sg_known_hosts）
ssh-keyscan -t ed25519 YOUR_VPS_IP > sg_known_hosts
```

将生成的私钥 `colab_sg_tunnel_ed25519` 和主机指纹 `sg_known_hosts` 复制到桌面控制台的密钥目录（配置页点击 **「打开密钥目录」**）。

---

## 第 2 步：配置 Nginx 反向代理块

在你的 Nginx HTTPS `server { ... }` 中添加如下反代块（包含 `# BEGIN COLAB_QWEN_PROXY` 标记，后续 `install_vps.sh` 可自动维护）：

```nginx
        # BEGIN COLAB_QWEN_PROXY
        location = /qwen {
            return 301 /qwen/;
        }
        location ^~ /qwen/ {
            proxy_pass http://127.0.0.1:18000/;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Connection "close";
            gzip off;
            tcp_nodelay on;
            proxy_buffering off;
            proxy_cache off;
            proxy_request_buffering on;
            chunked_transfer_encoding on;
            client_max_body_size 64m;
            client_body_timeout 300s;
            send_timeout 300s;
            proxy_connect_timeout 5s;
            proxy_send_timeout 600s;
            proxy_read_timeout 600s;
        }
        # END COLAB_QWEN_PROXY
```

---

## 第 3 步：一键安装并启动网关

将本仓库的 `dreammeet-gateway/` 目录上传至 VPS，执行：

```bash
cd dreammeet-gateway
# 将 YOUR-SECRET-KEY 替换为你的自定义 API Key（不传 --api-key 会自动生成高强度随机 Key）
sudo bash install_vps.sh --api-key "sk-qwen4-YOUR-SECRET-KEY"
```

安装脚本会自动完成：
1. 备份原有 Nginx / SSH 配置到 `/var/backups/dreammeet-gateway/`；
2. 安装 `/opt/dreammeet-gateway/dreammeet_gateway.py` 与 `/etc/dreammeet-gateway/config.json`（含 `/var/lib/dreammeet-gateway/node_meta.json` 硬件遥测持久化）；
3. 放行 `colabtun` 的 `18080` + `18100-18199` 回环监听白名单；
4. 注册并启动 `dreammeet-gateway.service`；
5. 自动开启 Linux **TCP BBR + fq + MTU probing**，大幅降低跨国长流式 SSE 断连率；
6. 打印实时 `/_gateway/status` 核验结果。

如需回滚：`sudo bash rollback_vps.sh`。

---

## 第 4 步：接入其他任意 Linux GPU 服务器（可选）

除了通过桌面控制台管理的 Colab 节点外，任何运行 `llama-server` / `vLLM` / `SGLang` / `Ollama` 的 Linux 服务器都可以用一条命令接入同一个负载均衡池，并自动在控制台展示硬件规格与运行时间：

```bash
bash dreammeet-gateway/connect_node.sh \
  --host YOUR_VPS_IP \
  --user colabtun \
  --local-port 8000 \
  --key ./colab_sg_tunnel_ed25519 \
  --known-hosts ./sg_known_hosts \
  --gateway-url "https://your-domain.example/qwen" \
  --api-key "sk-qwen4-YOUR-SECRET-KEY" \
  --label "autodl-h100-node"
```

---

## 网关管理接口速查

| 端点 | 方法 | 鉴权 | 用途 |
|---|---|---|---|
| `/_gateway/health` | `GET` | 无 | 网关自身存活探针 |
| `/health` | `GET` | 无 | 后端健康节点数与已聚合模型列表（无健康节点返回 `503`） |
| `/_gateway/status` | `GET` | Bearer / `x-api-key` | 完整集群状态、路由统计、各节点 GPU/CPU/RAM/磁盘/槽位/实际运行时长 |
| `/_gateway/node_meta` | `POST` | Bearer / `x-api-key` | 节点推送实时硬件遥测与真实 `started_at` 启动时间戳 |
| `/v1/models` | `GET` | Bearer / `x-api-key` | 聚合去重后的全集群模型列表 |
| `/slots` | `GET` | Bearer / `x-api-key` | 聚合各 `llama-server` 节点实时槽位详情 |
| `/v1/chat/completions`, `/v1/responses`, `/v1/messages` | `POST` | Bearer / `x-api-key` | 自动按模型匹配 + 前缀亲和 + 最小负载 + 零缓冲 SSE 转发 |
