#!/usr/bin/env bash
set -euo pipefail

# One-click idempotent installer for dreammeet-gateway on Debian 12 VPS.
# Safely upgrades single-port 18080 Nginx proxy -> multi-model LLM gateway (18000)
# with zero-downtime takeover of any existing 18080 tunnel + dynamic pool 18100-18199.

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "[ERROR] Please run as root (e.g. sudo bash install_vps.sh)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/dreammeet-gateway"
CONFIG_DIR="/etc/dreammeet-gateway"
CONFIG_FILE="${CONFIG_DIR}/config.json"
SERVICE_FILE="/etc/systemd/system/dreammeet-gateway.service"
NGINX_CONF="/etc/nginx/nginx.conf"
SSHD_DROPIN="/etc/ssh/sshd_config.d/99-colabtun.conf"
AUTH_KEYS="/home/colabtun/.ssh/authorized_keys"
BACKUP_ROOT="/var/backups/dreammeet-gateway"

GATEWAY_PORT=18000
LEGACY_PORT=18080
POOL_START=18100
POOL_END=18199
API_KEY=""
FORCE_CONFIG=0
SKIP_SSH=0
SKIP_NGINX=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --api-key) API_KEY="$2"; shift 2 ;;
    --gateway-port) GATEWAY_PORT="$2"; shift 2 ;;
    --legacy-port) LEGACY_PORT="$2"; shift 2 ;;
    --pool-start) POOL_START="$2"; shift 2 ;;
    --pool-end) POOL_END="$2"; shift 2 ;;
    --nginx-conf) NGINX_CONF="$2"; shift 2 ;;
    --force-config) FORCE_CONFIG=1; shift ;;
    --skip-ssh) SKIP_SSH=1; shift ;;
    --skip-nginx) SKIP_NGINX=1; shift ;;
    -h|--help)
      cat <<EOF
Usage: sudo bash install_vps.sh [options]
  --api-key <key>        Set unified gateway/backend API key (defaults to existing config or fixed key)
  --gateway-port <port>  Local port for dreammeet-gateway (default: 18000)
  --legacy-port <port>   Legacy tunnel port to keep active (default: 18080)
  --pool-start <port>    Dynamic tunnel port pool start (default: 18100)
  --pool-end <port>      Dynamic tunnel port pool end (default: 18199)
  --nginx-conf <path>    Path to nginx.conf (default: /etc/nginx/nginx.conf)
  --force-config         Overwrite existing ${CONFIG_FILE}
  --skip-ssh             Do not modify sshd_config.d / authorized_keys
  --skip-nginx           Do not modify nginx.conf
EOF
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

command -v python3 >/dev/null 2>&1 || { echo "[ERROR] python3 not found." >&2; exit 1; }
[[ -f "${SCRIPT_DIR}/dreammeet_gateway.py" ]] || { echo "[ERROR] dreammeet_gateway.py not found in ${SCRIPT_DIR}" >&2; exit 1; }

STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="${BACKUP_ROOT}/${STAMP}"
mkdir -p "${BACKUP_DIR}"
echo "=== [1/6] Creating backups in ${BACKUP_DIR} ==="
for f in "${NGINX_CONF}" "${SSHD_DROPIN}" "${AUTH_KEYS}" "${CONFIG_FILE}"; do
  if [[ -f "$f" ]]; then
    cp -a "$f" "${BACKUP_DIR}/$(basename "$f")"
    echo "  backed up: $f"
  fi
done
echo "${BACKUP_DIR}" > "${BACKUP_ROOT}/LATEST"

echo "=== [2/6] Installing gateway program & config ==="
mkdir -p "${INSTALL_DIR}" "${CONFIG_DIR}" /var/lib/dreammeet-gateway
install -m 0755 "${SCRIPT_DIR}/dreammeet_gateway.py" "${INSTALL_DIR}/dreammeet_gateway.py"
python3 -m py_compile "${INSTALL_DIR}/dreammeet_gateway.py"

if [[ ! -f "${CONFIG_FILE}" || "${FORCE_CONFIG}" -eq 1 ]]; then
  if [[ -z "${API_KEY}" ]]; then
    API_KEY="$(python3 -c 'import secrets; print("sk-qwen4-" + secrets.token_hex(20))')"
  fi
  python3 - "${CONFIG_FILE}" "${GATEWAY_PORT}" "${LEGACY_PORT}" "${POOL_START}" "${POOL_END}" "${API_KEY}" <<'PYEOF'
import json, sys
from pathlib import Path
cfg_path, gw_port, legacy_port, p_start, p_end, api_key = sys.argv[1:7]
cfg = {
    "listen_host": "127.0.0.1",
    "listen_port": int(gw_port),
    "discovery_mode": "auto",
    "legacy_ports": [int(legacy_port)],
    "port_pool_start": int(p_start),
    "port_pool_end": int(p_end),
    "static_backends": [],
    "gateway_api_keys": [api_key] if api_key else [],
    "backend_api_keys": [api_key] if api_key else [],
    "status_require_auth": True,
    "probe_interval_s": 5.0,
    "probe_timeout_s": 2.5,
    "unhealthy_threshold": 2,
    "connect_timeout_s": 5.0,
    "read_timeout_s": 600.0,
    "max_body_bytes": 67108864,
    "default_node_capacity": 4,
    "affinity_ttl_s": 1800.0,
    "affinity_max_entries": 4096,
    "affinity_overflow_delta": 0.5,
    "max_failover_attempts": 2,
    "default_model": "",
    "meta_state_file": "/var/lib/dreammeet-gateway/node_meta.json",
    "log_level": "INFO",
}
Path(cfg_path).write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PYEOF
  chmod 0600 "${CONFIG_FILE}"
  echo "  wrote config: ${CONFIG_FILE}"
else
  echo "  preserving existing config: ${CONFIG_FILE} (pass --force-config to overwrite)"
fi

if [[ "${SKIP_SSH}" -eq 0 ]]; then
  echo "=== [3/6] Updating SSH tunnel port whitelist (${LEGACY_PORT} + ${POOL_START}-${POOL_END}) ==="
  mkdir -p "$(dirname "${SSHD_DROPIN}")"
  python3 - "${SSHD_DROPIN}" "${LEGACY_PORT}" "${POOL_START}" "${POOL_END}" <<'PYEOF'
import sys
from pathlib import Path

dropin_path = Path(sys.argv[1])
legacy = int(sys.argv[2])
p_start = int(sys.argv[3])
p_end = int(sys.argv[4])

ports = [legacy] + [p for p in range(p_start, p_end + 1) if p != legacy]
# Chunk PermitListen lines (~100 ports max ~1600 bytes < OpenSSH 4096-byte line limit;
# if larger than 120 ports, split into chunks of 100 ports per PermitListen line).
chunks = [ports[i : i + 120] for i in range(0, len(ports), 120)]
permit_lines = [
    "    PermitListen " + " ".join(f"127.0.0.1:{p}" for p in chunk)
    for chunk in chunks
]

content = "\n".join(
    [
        "# Managed by dreammeet-gateway install_vps.sh",
        "Match User colabtun",
        "    AllowTcpForwarding remote",
        "    GatewayPorts no",
        "    PermitTTY no",
        "    X11Forwarding no",
        "    AllowAgentForwarding no",
        "    ClientAliveInterval 15",
        "    ClientAliveCountMax 3",
        *permit_lines,
        "",
    ]
)
dropin_path.write_text(content, encoding="utf-8")
PYEOF
  chmod 0644 "${SSHD_DROPIN}"

  if [[ -f "${AUTH_KEYS}" ]]; then
    python3 - "${AUTH_KEYS}" <<'PYEOF'
import re, sys
from pathlib import Path

p = Path(sys.argv[1])
lines = p.read_text(encoding="utf-8").splitlines()
out = []
for line in lines:
    s = line.strip()
    if not s or s.startswith("#"):
        out.append(line)
        continue
    if 'permitlisten=' in s:
        # Collapse any single-port permitlisten into loopback wildcard;
        # exact port whitelist is enforced by sshd_config.d/99-colabtun.conf.
        new_line = re.sub(r'(?:permitlisten="[^"]+",?)+', 'permitlisten="127.0.0.1:*"', line)
        # Ensure comma before next option if needed, never before ssh-*
        new_line = re.sub(r'permitlisten="127\.0\.0\.1:\*"(?=\S)', 'permitlisten="127.0.0.1:*",', new_line)
        out.append(new_line)
    else:
        out.append(line)
p.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF
    chown colabtun:colabtun "${AUTH_KEYS}" 2>/dev/null || true
    chmod 0600 "${AUTH_KEYS}"
  else
    echo "  [WARN] ${AUTH_KEYS} not found; skipped authorized_keys update."
  fi

  if ! sshd -t; then
    echo "[ERROR] sshd -t failed! Restoring SSH config backups..." >&2
    [[ -f "${BACKUP_DIR}/99-colabtun.conf" ]] && cp -a "${BACKUP_DIR}/99-colabtun.conf" "${SSHD_DROPIN}"
    [[ -f "${BACKUP_DIR}/authorized_keys" ]] && cp -a "${BACKUP_DIR}/authorized_keys" "${AUTH_KEYS}"
    exit 1
  fi
  systemctl reload ssh 2>/dev/null || systemctl reload sshd
  PL_COUNT="$(sshd -T -C user=colabtun 2>/dev/null | grep -i '^permitlisten ' | wc -w || true)"
  echo "  sshd reloaded cleanly (permitlisten tokens for colabtun: ${PL_COUNT})."
else
  echo "=== [3/6] Skipping SSH update (--skip-ssh) ==="
fi

echo "=== [4/6] Installing & starting systemd service ==="
cat > "${SERVICE_FILE}" <<EOF
[Unit]
Description=dreammeet Multi-Model LLM Routing Gateway
After=network.target ssh.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 -u ${INSTALL_DIR}/dreammeet_gateway.py --config ${CONFIG_FILE}
WorkingDirectory=${INSTALL_DIR}
Restart=always
RestartSec=2
LimitNOFILE=65536
NoNewPrivileges=true
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "${SERVICE_FILE}"
systemctl daemon-reload
systemctl enable dreammeet-gateway.service
systemctl restart dreammeet-gateway.service

READY=0
for _ in $(seq 1 20); do
  if curl -sf "http://127.0.0.1:${GATEWAY_PORT}/_gateway/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 0.5
done
if [[ "${READY}" -ne 1 ]]; then
  echo "[ERROR] dreammeet-gateway failed to become healthy on 127.0.0.1:${GATEWAY_PORT}!" >&2
  journalctl -u dreammeet-gateway.service -n 40 --no-pager >&2 || true
  exit 1
fi
echo "  dreammeet-gateway is UP on 127.0.0.1:${GATEWAY_PORT}."

if [[ "${SKIP_NGINX}" -eq 0 ]]; then
  echo "=== [5/6] Updating Nginx /qwen/ reverse proxy -> 127.0.0.1:${GATEWAY_PORT} ==="
  if [[ ! -f "${NGINX_CONF}" ]]; then
    echo "[ERROR] Nginx config not found: ${NGINX_CONF}" >&2
    exit 1
  fi
  python3 - "${NGINX_CONF}" "${GATEWAY_PORT}" <<'PYEOF'
import re, sys
from pathlib import Path

conf_path = Path(sys.argv[1])
gw_port = int(sys.argv[2])
text = conf_path.read_text(encoding="utf-8")

begin_marker = "# BEGIN COLAB_QWEN_PROXY"
end_marker = "# END COLAB_QWEN_PROXY"

block = f"""        {begin_marker}
        location = /qwen {{
            return 301 /qwen/;
        }}
        location ^~ /qwen/ {{
            proxy_pass http://127.0.0.1:{gw_port}/;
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
        }}
        {end_marker}"""

pattern = re.compile(r"[ \t]*# BEGIN COLAB_QWEN_PROXY.*?# END COLAB_QWEN_PROXY", re.S)
if not pattern.search(text):
    raise SystemExit(
        "Could not find '# BEGIN COLAB_QWEN_PROXY ... # END COLAB_QWEN_PROXY' block in "
        + str(conf_path)
        + ". Please update Nginx manually or pass --skip-nginx."
    )

new_text = pattern.sub(block, text, count=1)
conf_path.write_text(new_text, encoding="utf-8")
PYEOF

  if ! nginx -t; then
    echo "[ERROR] nginx -t failed! Restoring ${NGINX_CONF} from backup..." >&2
    cp -a "${BACKUP_DIR}/$(basename "${NGINX_CONF}")" "${NGINX_CONF}"
    exit 1
  fi
  systemctl reload nginx
  echo "  Nginx reloaded cleanly (zero-downtime switch complete)."
else
  echo "=== [5/6] Skipping Nginx update (--skip-nginx) ==="
fi

echo "=== [5.5/6] Configuring Linux TCP BBR + fq for long-distance SSE stability ==="
modprobe tcp_bbr 2>/dev/null || true
modprobe sch_fq 2>/dev/null || true
if sysctl -n net.ipv4.tcp_available_congestion_control 2>/dev/null | grep -qw bbr; then
  cat > /etc/sysctl.d/99-dreammeet-bbr.conf <<'SYSCTL'
# Managed by dreammeet-gateway install_vps.sh
# Prevent CUBIC cwnd collapse on high-RTT / lossy international streaming links
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.ipv4.tcp_mtu_probing = 1
net.ipv4.tcp_keepalive_time = 60
net.ipv4.tcp_keepalive_intvl = 15
net.ipv4.tcp_keepalive_probes = 4
SYSCTL
  sysctl -p /etc/sysctl.d/99-dreammeet-bbr.conf >/dev/null
  echo "  TCP congestion control active: $(sysctl -n net.ipv4.tcp_congestion_control) (qdisc: $(sysctl -n net.core.default_qdisc))"
else
  echo "  [WARN] tcp_bbr not available on this kernel; keeping $(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null || echo default)."
fi

echo "=== [6/6] Post-install live verification ==="
GW_KEY="$(python3 -c "import json; d=json.load(open('${CONFIG_FILE}')); ks=d.get('gateway_api_keys') or []; print(ks[0] if ks else '')")"
echo "--- Local /_gateway/status ---"
if [[ -n "${GW_KEY}" ]]; then
  curl -sS -H "Authorization: Bearer ${GW_KEY}" "http://127.0.0.1:${GATEWAY_PORT}/_gateway/status" | python3 -m json.tool || true
else
  curl -sS "http://127.0.0.1:${GATEWAY_PORT}/_gateway/status" | python3 -m json.tool || true
fi
echo ""
echo "Install complete! Backup saved in: ${BACKUP_DIR}"
echo "To rollback anytime: sudo bash ${SCRIPT_DIR}/rollback_vps.sh"
