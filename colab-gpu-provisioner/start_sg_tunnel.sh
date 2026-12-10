#!/usr/bin/env bash
set -euo pipefail

SG_HOST="${SG_TUNNEL_HOST:-43.134.63.122}"
SG_PORT="${SG_TUNNEL_PORT:-22}"
SG_USER="${SG_TUNNEL_USER:-colabtun}"
LOCAL_PORT="${QWEN4_PORT:-18080}"
PRIMARY_REMOTE_PORT="${SG_TUNNEL_REMOTE_PORT:-18080}"
PORT_POOL="${SG_TUNNEL_PORT_POOL:-18100-18199}"
SG_PUBLIC_URL="${SG_TUNNEL_PUBLIC_URL:-}"
QWEN4_API_KEY="${QWEN4_API_KEY:-}"
KEY_FILE="/content/.colab_sg_tunnel_ed25519"
KNOWN_HOSTS="/content/.sg_known_hosts"
LOG_FILE="/content/sg-tunnel.log"
PID_FILE="/content/sg-tunnel.pid"
PORT_STATE_FILE="/content/sg-tunnel.port"

chmod 600 "$KEY_FILE" "$KNOWN_HOSTS"

# Stop any prior tunnel watchdog
if [[ -f "$PID_FILE" ]]; then
  old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
    kill "$old_pid" 2>/dev/null || true
    sleep 1
  fi
fi
pkill -f "127\\.0\\.0\\.1:[0-9]+:127\\.0\\.0\\.1:${LOCAL_PORT}.*${SG_USER}@${SG_HOST}" 2>/dev/null || true
sleep 1

setsid env \
  SG_HOST="$SG_HOST" \
  SG_PORT="$SG_PORT" \
  SG_USER="$SG_USER" \
  LOCAL_PORT="$LOCAL_PORT" \
  PRIMARY_REMOTE_PORT="$PRIMARY_REMOTE_PORT" \
  PORT_POOL="$PORT_POOL" \
  SG_PUBLIC_URL="$SG_PUBLIC_URL" \
  QWEN4_API_KEY="$QWEN4_API_KEY" \
  KEY_FILE="$KEY_FILE" \
  KNOWN_HOSTS="$KNOWN_HOSTS" \
  PORT_STATE_FILE="$PORT_STATE_FILE" \
  bash -c '
  trap "" INT HUP
  POOL_MIN=0
  POOL_MAX=0
  POOL_SPAN=0
  if [[ "$PORT_POOL" =~ ^([0-9]+)-([0-9]+)$ ]]; then
    POOL_MIN="${BASH_REMATCH[1]}"
    POOL_MAX="${BASH_REMATCH[2]}"
    if (( POOL_MAX >= POOL_MIN )); then
      POOL_SPAN=$(( POOL_MAX - POOL_MIN + 1 ))
    fi
  fi

  push_node_meta() {
    local rport="$1"
    command -v python3 >/dev/null 2>&1 || return 0
    python3 - "$rport" "$SG_PUBLIC_URL" "$QWEN4_API_KEY" <<'\''PY'\'' >/dev/null 2>&1 || true
import json, os, shutil, socket, subprocess, sys, time, urllib.request
port = int(sys.argv[1])
gw_url = (sys.argv[2] or "").strip().rstrip("/")
api_key = (sys.argv[3] or "").strip()
dep = {}
for p in ("/content/deploy_result.json",):
    if os.path.exists(p):
        try:
            dep = json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
if not gw_url and os.path.exists("/content/config.json"):
    try:
        gw_url = str(json.load(open("/content/config.json", encoding="utf-8")).get("sg_fixed_url") or "").strip().rstrip("/")
    except Exception:
        pass
if not gw_url:
    gw_url = str(dep.get("sg_fixed_url") or "").strip().rstrip("/")
if not api_key and os.path.exists("/content/qwen4_api_key.txt"):
    try:
        api_key = open("/content/qwen4_api_key.txt", encoding="utf-8").read().strip()
    except Exception:
        pass
if not api_key:
    api_key = str(dep.get("api_key") or "").strip()
if not gw_url:
    sys.exit(0)
hw = dict(dep.get("hardware") or {})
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
    if not hw.get("cpu_model"):
        for ln in open("/proc/cpuinfo", encoding="utf-8", errors="ignore"):
            if ln.lower().startswith("model name"):
                hw["cpu_model"] = ln.split(":", 1)[-1].strip()
                break
    hw["cpu_cores"] = int(os.cpu_count() or hw.get("cpu_cores") or 0)
    def _cpu_times():
        parts = [int(x) for x in open("/proc/stat", encoding="utf-8").readline().split()[1:9]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        return sum(parts), idle
    t1, i1 = _cpu_times()
    time.sleep(0.25)
    t2, i2 = _cpu_times()
    dt_cpu = t2 - t1
    if dt_cpu > 0:
        hw["cpu_util_pct"] = round(max(0.0, min(100.0, (1.0 - (i2 - i1) / dt_cpu) * 100.0)), 1)
except Exception:
    pass
try:
    dt, _, df = shutil.disk_usage("/content" if os.path.exists("/content") else "/")
    hw["disk_total_gib"] = round(dt / (1024 ** 3), 1)
    hw["disk_free_gib"] = round(df / (1024 ** 3), 1)
except Exception:
    pass
hw.setdefault("hostname", socket.gethostname())
vm_up = None
try:
    vm_up = round(float(open("/proc/uptime", encoding="utf-8").read().split()[0]), 1)
except Exception:
    pass
rt = {}
for k in ("quant", "ctx_size", "ctx_per_slot", "kv_type", "parallel", "mtp_enabled", "vision_enabled", "cloudflare_url", "gpu_ple_resident", "cache_ram_mib", "account"):
    if dep.get(k) is not None:
        rt[k] = dep[k]
if not rt.get("account") and os.path.exists("/content/config.json"):
    try:
        c = json.load(open("/content/config.json", encoding="utf-8"))
        if c.get("colab_account"):
            rt["account"] = str(c["colab_account"]).strip()
        if c.get("node_label") and not rt.get("label"):
            rt["label"] = str(c["node_label"]).strip()
    except Exception:
        pass
payload = {"port": port, "hardware": hw, "runtime": rt}
if dep.get("started_at"):
    payload["started_at"] = dep["started_at"]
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

  current_port="$PRIMARY_REMOTE_PORT"
  tried_in_cycle=0
  err_tmp="$(mktemp /tmp/sg-tunnel-err.XXXXXX)"
  meta_pid=""
  trap '\''[[ -n "${meta_pid:-}" ]] && kill "$meta_pid" 2>/dev/null || true; rm -f "$err_tmp"'\'' EXIT

  while true; do
    echo "$current_port" > "$PORT_STATE_FILE"
    echo "[$(date -Is)] Connecting reverse tunnel -> ${SG_USER}@${SG_HOST}:${SG_PORT} (remote 127.0.0.1:${current_port} -> local 127.0.0.1:${LOCAL_PORT})"
    t0="$(date +%s)"
    : > "$err_tmp"
    (
      sleep 6
      while true; do
        push_node_meta "$current_port"
        sleep 60
      done
    ) &
    meta_pid=$!
    rc=0
    ssh -i "$KEY_FILE" \
        -p "$SG_PORT" \
        -o UserKnownHostsFile="$KNOWN_HOSTS" \
        -o StrictHostKeyChecking=yes \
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
        "${SG_USER}@${SG_HOST}" 2>"$err_tmp" || rc=$?
    kill "$meta_pid" 2>/dev/null || true
    wait "$meta_pid" 2>/dev/null || true
    meta_pid=""
    t1="$(date +%s)"
    elapsed=$(( t1 - t0 ))
    if [[ -s "$err_tmp" ]]; then
      cat "$err_tmp"
    fi

    if (( POOL_SPAN > 0 )) && grep -qiE "remote port forwarding failed|cannot listen to port" "$err_tmp"; then
      tried_in_cycle=$(( tried_in_cycle + 1 ))
      if (( current_port == PRIMARY_REMOTE_PORT && (current_port < POOL_MIN || current_port > POOL_MAX) )); then
        current_port=$(( POOL_MIN + (RANDOM % POOL_SPAN) ))
      else
        current_port=$(( current_port + 1 ))
        if (( current_port > POOL_MAX )); then
          current_port="$POOL_MIN"
        fi
      fi
      if (( tried_in_cycle >= POOL_SPAN )); then
        echo "[$(date -Is)] All ${POOL_SPAN} pool ports busy; retrying in 5s..."
        tried_in_cycle=0
        sleep 5
      else
        echo "[$(date -Is)] Remote port occupied; advancing to ${current_port}..."
        sleep 0.3
      fi
    elif (( elapsed >= 10 )); then
      tried_in_cycle=0
      echo "[$(date -Is)] Tunnel exited after ${elapsed}s (rc=${rc}); reconnecting to ${current_port} in 3s..."
      sleep 3
    else
      echo "[$(date -Is)] SSH exited in ${elapsed}s (rc=${rc}); retrying ${current_port} in 3s..."
      sleep 3
    fi
  done
' >>"$LOG_FILE" 2>&1 </dev/null &

echo $! >"$PID_FILE"
sleep 3
echo "WATCHDOG_PID=$(cat "$PID_FILE")"
echo "CLAIMED_REMOTE_PORT=$(cat "$PORT_STATE_FILE" 2>/dev/null || echo '?')"
ps -ef | grep -E "${SG_USER}@${SG_HOST}" | grep -v grep || true
tail -n 10 "$LOG_FILE" || true
