#!/usr/bin/env bash
set -euo pipefail

# Universal reverse-tunnel connector for ANY Linux GPU server (Colab, AutoDL,
# RunPod, Vast.ai, bare metal) running ANY OpenAI/Anthropic-compatible model
# server (llama-server, vLLM, SGLang, Ollama, TGI, etc.).
#
# Automatically claims a free port on dreammeet VPS (tries primary port 18080
# first for backward compatibility, then picks a free port in 18100-18199).

SG_HOST="${SG_TUNNEL_HOST:-YOUR_VPS_IP}"
SG_SSH_PORT="${SG_TUNNEL_SSH_PORT:-22}"
SG_USER="${SG_TUNNEL_USER:-colabtun}"
LOCAL_PORT="${LOCAL_PORT:-${QWEN4_PORT:-18080}}"
PRIMARY_PORT="${SG_TUNNEL_REMOTE_PORT:-18080}"
PORT_POOL="${SG_TUNNEL_PORT_POOL:-18100-18199}"
GATEWAY_URL="${SG_TUNNEL_PUBLIC_URL:-}"
GATEWAY_API_KEY="${QWEN4_API_KEY:-}"
NODE_LABEL="${NODE_LABEL:-}"
NODE_ACCOUNT="${NODE_ACCOUNT:-}"
KEY_FILE="${SG_TUNNEL_KEY:-./colab_sg_tunnel_ed25519}"
KNOWN_HOSTS="${SG_TUNNEL_KNOWN_HOSTS:-./sg_known_hosts}"
LOG_FILE="${SG_TUNNEL_LOG:-/tmp/dreammeet-tunnel.log}"
PID_FILE="${SG_TUNNEL_PID:-/tmp/dreammeet-tunnel.pid}"
PORT_STATE_FILE="${SG_TUNNEL_PORT_FILE:-/tmp/dreammeet-tunnel.port}"
FOREGROUND=0
DETACHED_CHILD=0
ACTION="start"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) SG_HOST="$2"; shift 2 ;;
    --user) SG_USER="$2"; shift 2 ;;
    --ssh-port) SG_SSH_PORT="$2"; shift 2 ;;
    --local-port) LOCAL_PORT="$2"; shift 2 ;;
    --primary-port) PRIMARY_PORT="$2"; shift 2 ;;
    --pool) PORT_POOL="$2"; shift 2 ;;
    --gateway-url) GATEWAY_URL="$2"; shift 2 ;;
    --api-key) GATEWAY_API_KEY="$2"; shift 2 ;;
    --label) NODE_LABEL="$2"; shift 2 ;;
    --account) NODE_ACCOUNT="$2"; shift 2 ;;
    --key) KEY_FILE="$2"; shift 2 ;;
    --known-hosts) KNOWN_HOSTS="$2"; shift 2 ;;
    --log) LOG_FILE="$2"; shift 2 ;;
    --pid-file) PID_FILE="$2"; shift 2 ;;
    --port-file) PORT_STATE_FILE="$2"; shift 2 ;;
    --foreground) FOREGROUND=1; shift ;;
    --detached-child) FOREGROUND=1; DETACHED_CHILD=1; shift ;;
    --stop) ACTION="stop"; shift ;;
    --status) ACTION="status"; shift ;;
    -h|--help)
      cat <<EOF
Usage: bash connect_node.sh [options]
  --host <ip/domain>      VPS SSH host (default: YOUR_VPS_IP)
  --user <user>           VPS tunnel user (default: colabtun)
  --ssh-port <port>       VPS SSH port (default: 22)
  --local-port <port>     Local model server port, e.g. 18080 / 8000 / 11434 (default: 18080)
  --primary-port <port>   First remote port to try (default: 18080)
  --pool <start-end>      Remote port pool for multi-server failover (default: 18100-18199; "none" to pin primary)
  --gateway-url <url>     Optional gateway URL for pushing GPU/CPU/RAM/uptime telemetry (e.g. https://your-domain/qwen)
  --api-key <key>         Optional gateway API key for telemetry auth
  --label <name>          Optional friendly node label shown in console
  --account <email/id>    Optional owning account identifier (masked in console UI)
  --key <path>            Path to colab_sg_tunnel_ed25519 private key
  --known-hosts <path>    Path to sg_known_hosts (if omitted, StrictHostKeyChecking=accept-new)
  --log <path>            Log file path (default: /tmp/dreammeet-tunnel.log)
  --foreground            Run watchdog in foreground (useful for systemd/docker)
  --stop                  Stop background tunnel watchdog
  --status                Show current tunnel status & claimed remote port
EOF
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

stop_existing() {
  if [[ -f "${PID_FILE}" ]]; then
    local old_pid
    old_pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
    if [[ -n "${old_pid}" && "${old_pid}" != "$$" ]] && kill -0 "${old_pid}" 2>/dev/null; then
      kill "${old_pid}" 2>/dev/null || true
      sleep 1
    fi
    rm -f "${PID_FILE}"
  fi
  pkill -f "127\\.0\\.0\\.1:[0-9]+:127\\.0\\.0\\.1:${LOCAL_PORT}.*${SG_USER}@${SG_HOST}" 2>/dev/null || true
  rm -f "${PORT_STATE_FILE}"
}

if [[ "${ACTION}" == "stop" ]]; then
  stop_existing
  echo "Tunnel stopped."
  exit 0
fi

if [[ "${ACTION}" == "status" ]]; then
  if [[ -f "${PID_FILE}" ]]; then
    pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
    if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
      rport="$(cat "${PORT_STATE_FILE}" 2>/dev/null || echo '?')"
      echo "RUNNING (watchdog PID=${pid}, remote=127.0.0.1:${rport} -> local=127.0.0.1:${LOCAL_PORT})"
      tail -n 10 "${LOG_FILE}" 2>/dev/null || true
      exit 0
    fi
  fi
  echo "NOT RUNNING"
  exit 1
fi

[[ -f "${KEY_FILE}" ]] || { echo "[ERROR] Key file not found: ${KEY_FILE}" >&2; exit 1; }
chmod 600 "${KEY_FILE}"

SSH_HOSTKEY_OPTS=()
if [[ -n "${KNOWN_HOSTS}" && -f "${KNOWN_HOSTS}" ]]; then
  chmod 600 "${KNOWN_HOSTS}"
  SSH_HOSTKEY_OPTS=(-o "UserKnownHostsFile=${KNOWN_HOSTS}" -o "StrictHostKeyChecking=yes")
else
  SSH_HOSTKEY_OPTS=(-o "StrictHostKeyChecking=accept-new")
fi

POOL_MIN=0
POOL_MAX=0
if [[ "${PORT_POOL}" =~ ^([0-9]+)-([0-9]+)$ ]]; then
  POOL_MIN="${BASH_REMATCH[1]}"
  POOL_MAX="${BASH_REMATCH[2]}"
fi

push_node_meta() {
  local rport="$1"
  [[ -n "${GATEWAY_URL}" ]] || return 0
  command -v python3 >/dev/null 2>&1 || return 0
  python3 - "$rport" "${GATEWAY_URL%/}" "${GATEWAY_API_KEY}" "${NODE_LABEL}" "${NODE_ACCOUNT}" <<'PY' >/dev/null 2>&1 || true
import json, os, shutil, socket, subprocess, sys, urllib.request
port, gw_url, api_key, label, account = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
hw = {"hostname": socket.gethostname(), "instance_type": "Linux GPU"}
try:
    line = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu,driver_version", "--format=csv,noheader"],
        text=True, timeout=5
    ).splitlines()[0]
    parts = [x.strip() for x in line.split(",")]
    hw["gpu_name"] = parts[0]
    hw["vram_total_gib"] = round(float(parts[1].split()[0]) / 1024.0, 1)
    hw["vram_used_gib"] = round(float(parts[2].split()[0]) / 1024.0, 1)
    hw["gpu_util_pct"] = int(float(parts[3].replace("%", "").strip()))
    if len(parts) > 4:
        hw["driver_version"] = parts[4]
except Exception:
    pass
try:
    mt, ma = 0.0, 0.0
    for ln in open("/proc/meminfo", encoding="utf-8"):
        if ln.startswith("MemTotal:"):
            mt = int(ln.split()[1]) / (1024 ** 2)
        elif ln.startswith("MemAvailable:"):
            ma = int(ln.split()[1]) / (1024 ** 2)
    if mt > 0:
        hw["ram_total_gib"] = round(mt, 1)
        if ma > 0:
            hw["ram_used_gib"] = round(max(0.0, mt - ma), 1)
except Exception:
    pass
try:
    for ln in open("/proc/cpuinfo", encoding="utf-8", errors="ignore"):
        if ln.lower().startswith("model name"):
            hw["cpu_model"] = ln.split(":", 1)[-1].strip()
            break
    hw["cpu_cores"] = int(os.cpu_count() or 0)
except Exception:
    pass
try:
    dt, _, df = shutil.disk_usage("/")
    hw["disk_total_gib"] = round(dt / (1024 ** 3), 1)
    hw["disk_free_gib"] = round(df / (1024 ** 3), 1)
except Exception:
    pass
vm_up = None
try:
    vm_up = round(float(open("/proc/uptime", encoding="utf-8").read().split()[0]), 1)
except Exception:
    pass
rt = {}
if label:
    rt["label"] = label
if account:
    rt["account"] = account
payload = {"port": port, "hardware": hw, "runtime": rt}
if vm_up is not None:
    payload["vm_uptime_s"] = vm_up
req = urllib.request.Request(
    gw_url + "/_gateway/node_meta",
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + api_key} if api_key else {})},
    method="POST",
)
urllib.request.urlopen(req, timeout=8).read()
PY
}

run_watchdog() {
  if [[ "${DETACHED_CHILD}" -eq 1 ]]; then
    trap '' INT HUP
  fi
  local current_port="${PRIMARY_PORT}"
  local tried_in_cycle=0
  local pool_span=0
  if (( POOL_MIN > 0 && POOL_MAX >= POOL_MIN )); then
    pool_span=$(( POOL_MAX - POOL_MIN + 1 ))
  fi

  local err_tmp meta_pid=""
  err_tmp="$(mktemp /tmp/dreammeet-ssh-err.XXXXXX)"
  trap '[[ -n "${meta_pid:-}" ]] && kill "${meta_pid}" 2>/dev/null || true; rm -f "${err_tmp}"' EXIT

  while true; do
    echo "${current_port}" > "${PORT_STATE_FILE}"
    echo "[$(date -Is)] Connecting -> ${SG_USER}@${SG_HOST}:${SG_SSH_PORT} (remote 127.0.0.1:${current_port} -> local 127.0.0.1:${LOCAL_PORT})"
    local t0 t1 elapsed rc=0
    t0="$(date +%s)"
    : > "${err_tmp}"
    (
      sleep 6
      while true; do
        push_node_meta "${current_port}"
        sleep 60
      done
    ) &
    meta_pid=$!
    ssh -i "${KEY_FILE}" \
        -p "${SG_SSH_PORT}" \
        "${SSH_HOSTKEY_OPTS[@]}" \
        -o IdentitiesOnly=yes \
        -o BatchMode=yes \
        -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=15 \
        -o ServerAliveCountMax=3 \
        -o ConnectTimeout=10 \
        -o TCPKeepAlive=yes \
        -o Compression=yes \
        -N -T \
        -R "127.0.0.1:${current_port}:127.0.0.1:${LOCAL_PORT}" \
        "${SG_USER}@${SG_HOST}" 2>"${err_tmp}" || rc=$?
    kill "${meta_pid}" 2>/dev/null || true
    wait "${meta_pid}" 2>/dev/null || true
    meta_pid=""
    t1="$(date +%s)"
    elapsed=$(( t1 - t0 ))
    if [[ -s "${err_tmp}" ]]; then
      cat "${err_tmp}"
    fi

    if (( pool_span > 0 )) && grep -qiE "remote port forwarding failed|cannot listen to port" "${err_tmp}"; then
      tried_in_cycle=$(( tried_in_cycle + 1 ))
      if (( current_port == PRIMARY_PORT && (current_port < POOL_MIN || current_port > POOL_MAX) )); then
        current_port=$(( POOL_MIN + (RANDOM % pool_span) ))
      else
        current_port=$(( current_port + 1 ))
        if (( current_port > POOL_MAX )); then
          current_port="${POOL_MIN}"
        fi
      fi
      if (( tried_in_cycle >= pool_span )); then
        echo "[$(date -Is)] All ${pool_span} pool ports appeared busy; sleeping 5s before next cycle..."
        tried_in_cycle=0
        sleep 5
      else
        echo "[$(date -Is)] Port occupied; trying next remote port ${current_port}..."
        sleep 0.3
      fi
    elif (( elapsed >= 10 )); then
      tried_in_cycle=0
      echo "[$(date -Is)] Tunnel exited after ${elapsed}s (rc=${rc}); reconnecting to port ${current_port} in 3s..."
      sleep 3
    else
      echo "[$(date -Is)] SSH exited in ${elapsed}s (rc=${rc}); retrying port ${current_port} in 3s..."
      sleep 3
    fi
  done
}

if [[ "${DETACHED_CHILD}" -eq 0 ]]; then
  stop_existing
  sleep 0.5
fi

if [[ "${FOREGROUND}" -eq 1 ]]; then
  echo $$ > "${PID_FILE}"
  run_watchdog
else
  setsid env \
    SG_TUNNEL_HOST="${SG_HOST}" \
    SG_TUNNEL_SSH_PORT="${SG_SSH_PORT}" \
    SG_TUNNEL_USER="${SG_USER}" \
    LOCAL_PORT="${LOCAL_PORT}" \
    SG_TUNNEL_REMOTE_PORT="${PRIMARY_PORT}" \
    SG_TUNNEL_PORT_POOL="${PORT_POOL}" \
    SG_TUNNEL_PUBLIC_URL="${GATEWAY_URL}" \
    QWEN4_API_KEY="${GATEWAY_API_KEY}" \
    NODE_LABEL="${NODE_LABEL}" \
    NODE_ACCOUNT="${NODE_ACCOUNT}" \
    SG_TUNNEL_KEY="${KEY_FILE}" \
    SG_TUNNEL_KNOWN_HOSTS="${KNOWN_HOSTS}" \
    SG_TUNNEL_LOG="${LOG_FILE}" \
    SG_TUNNEL_PID="${PID_FILE}" \
    SG_TUNNEL_PORT_FILE="${PORT_STATE_FILE}" \
    bash "${SCRIPT_PATH}" --detached-child >>"${LOG_FILE}" 2>&1 </dev/null &
  echo $! > "${PID_FILE}"
  sleep 2
  echo "WATCHDOG_PID=$(cat "${PID_FILE}")"
  echo "CLAIMED_PORT=$(cat "${PORT_STATE_FILE}" 2>/dev/null || echo '?')"
  tail -n 10 "${LOG_FILE}" 2>/dev/null || true
fi
