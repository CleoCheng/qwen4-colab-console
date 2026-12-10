#!/usr/bin/env bash
set -euo pipefail

# Linux one-command headless deploy & auto-register to dreammeet-gateway.
#
# Works on ANY Linux server (e.g., Seoul VPS) running google-colab-cli:
#   1. With --skip-if-serving, first runs a ZERO-DISRUPTION pre-check via
#      `colab sessions` + `state/deployed_endpoint.txt` + dreammeet gateway
#      `/_gateway/status` (~1s, never stops keepalive or restarts kernel when
#      the current VM is already healthy in the pool!).
#   2. When a new bare VM is detected (or tunnel unhealthy), pauses keepalive,
#      frees a BUSY kernel if needed, uploads unified API key / SSH tunnel key /
#      dynamic port-pool start_sg_tunnel.sh (18080 -> 18100-18199) / tuned
#      deploy_qwen4.py (768K q8_0 KV, parallel=3, safe_kv_pool) / config.json,
#      deploys llama-server, verifies gateway registration, and resumes keepalive.
#
# Examples:
#   # Deploy immediately onto an already-provisioned bare G4 VM:
#   bash linux_auto_deploy.sh --session auto-g4 \
#     --stop-keepalive "cd /root/Qwen4保活 && ./colab_svc.sh stop" \
#     --start-keepalive "cd /root/Qwen4保活 && ./colab_svc.sh start"
#
#   # Safe cron watchdog (use flock, NEVER pgrep -f!):
#   */5 * * * * flock -n /tmp/qwen4-auto-deploy.lock bash /root/qwen4-deploy/linux_auto_deploy.sh \
#     --session auto-g4 --colab-exe /root/.local/bin/colab --timeout 6000 --skip-if-serving \
#     --stop-keepalive "cd /root/Qwen4保活 && ./colab_svc.sh stop" \
#     --start-keepalive "cd /root/Qwen4保活 && ./colab_svc.sh start" >> /root/qwen4-deploy/state/cron-deploy.log 2>&1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

SESSION="auto-g4"
COLAB_EXE="${COLAB_EXE:-}"
COLAB_AUTH="${COLAB_AUTH:-oauth2}"
GATEWAY_URL="${SG_TUNNEL_PUBLIC_URL:-https://your-domain.example/qwen}"
API_KEY_FILE="${SCRIPT_DIR}/state/fixed_api_key.txt"
TUNNEL_KEY="${SCRIPT_DIR}/keys/colab_sg_tunnel_ed25519"
KNOWN_HOSTS="${SCRIPT_DIR}/keys/sg_known_hosts"
TUNNEL_SCRIPT="${SCRIPT_DIR}/start_sg_tunnel.sh"
DEPLOY_SCRIPT="${SCRIPT_DIR}/deploy_qwen4.py"
CONFIG_JSON="${SCRIPT_DIR}/config.json"
STATE_DIR="${SCRIPT_DIR}/state"
DEPLOY_TIMEOUT=1500
SKIP_IF_SERVING=0
AUTO_RESTART_KERNEL=1
STOP_KEEPALIVE_CMD=""
START_KEEPALIVE_CMD=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    -s|--session) SESSION="$2"; shift 2 ;;
    --colab-exe) COLAB_EXE="$2"; shift 2 ;;
    --auth) COLAB_AUTH="$2"; shift 2 ;;
    --gateway-url) GATEWAY_URL="${2%/}"; shift 2 ;;
    --api-key-file) API_KEY_FILE="$2"; shift 2 ;;
    --key) TUNNEL_KEY="$2"; shift 2 ;;
    --known-hosts) KNOWN_HOSTS="$2"; shift 2 ;;
    --config) CONFIG_JSON="$2"; shift 2 ;;
    --timeout) DEPLOY_TIMEOUT="$2"; shift 2 ;;
    --skip-if-serving) SKIP_IF_SERVING=1; shift ;;
    --no-restart-kernel) AUTO_RESTART_KERNEL=0; shift ;;
    --stop-keepalive) STOP_KEEPALIVE_CMD="$2"; shift 2 ;;
    --start-keepalive) START_KEEPALIVE_CMD="$2"; shift 2 ;;
    -h|--help)
      sed -n '4,28p' "$0"
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

if [[ -z "${COLAB_EXE}" ]]; then
  if command -v colab >/dev/null 2>&1; then
    COLAB_EXE="$(command -v colab)"
  elif [[ -x "${HOME}/.local/bin/colab" ]]; then
    COLAB_EXE="${HOME}/.local/bin/colab"
  else
    echo "[ERROR] colab CLI not found in PATH or ~/.local/bin/colab. Pass --colab-exe <path>." >&2
    exit 1
  fi
fi

for req in "${TUNNEL_KEY}" "${KNOWN_HOSTS}" "${TUNNEL_SCRIPT}" "${DEPLOY_SCRIPT}" "${API_KEY_FILE}"; do
  if [[ ! -f "${req}" ]]; then
    echo "[ERROR] Missing required asset: ${req}" >&2
    exit 1
  fi
done

mkdir -p "${STATE_DIR}"
API_KEY="$(tr -d '\r\n ' < "${API_KEY_FILE}")"
COLAB_BASE=("${COLAB_EXE}" --no-public-api --auth "${COLAB_AUTH}")
ENDPOINT_FILE="${STATE_DIR}/deployed_endpoint.txt"
PORT_FILE="${STATE_DIR}/sg-tunnel.port"

KEEPALIVE_STOPPED=0
TMP_CFG=""
cleanup() {
  if [[ -n "${TMP_CFG}" && -f "${TMP_CFG}" ]]; then
    rm -f "${TMP_CFG}"
  fi
  if [[ "${KEEPALIVE_STOPPED}" -eq 1 && -n "${START_KEEPALIVE_CMD}" ]]; then
    log "Resuming keepalive: ${START_KEEPALIVE_CMD}"
    bash -c "${START_KEEPALIVE_CMD}" || log "[WARN] Failed to resume keepalive"
  fi
}
trap cleanup EXIT

# Helper: resolve active (session_name, endpoint) for $SESSION via read-only `colab sessions`
resolve_active_session() {
  local out
  out="$("${COLAB_BASE[@]}" sessions 2>/dev/null || true)"
  SESS_OUT="${out}" python3 - "${SESSION}" <<'PYEOF'
import os, re, sys
target = sys.argv[1]
text = os.environ.get("SESS_OUT", "")
pat = re.compile(r"\[([^\]]+)\]\s+(\S+)\s*\|\s*Hardware:\s*([A-Za-z0-9_]+)")
matches = [m.groups() for line in text.splitlines() if (m := pat.match(line.strip()))]
for name, ep, _hw in matches:
    if name == target:
        print(f"{name}\t{ep}")
        raise SystemExit(0)
if len(matches) == 1:
    print(f"{matches[0][0]}\t{matches[0][1]}")
PYEOF
}

get_active_endpoint() {
  local resolved
  resolved="$(resolve_active_session)"
  if [[ -n "${resolved}" ]]; then
    printf '%s\n' "${resolved#*$'\t'}"
  fi
}

# Helper: check whether 127.0.0.1:<port> is healthy in dreammeet-gateway
gateway_port_healthy() {
  local port="$1"
  [[ -n "${port}" ]] || return 1
  local gw_json
  gw_json="$(curl -fsS --max-time 8 -H "Authorization: Bearer ${API_KEY}" "${GATEWAY_URL}/_gateway/status" 2>/dev/null || true)"
  [[ -n "${gw_json}" ]] || return 1
  GW_JSON="${gw_json}" python3 - "${port}" <<'PYEOF' >/dev/null 2>&1
import json, os, sys
port = sys.argv[1].strip()
data = json.loads(os.environ["GW_JSON"])
nodes = data.get("nodes") or []
ok = any(n.get("id") == f"127.0.0.1:{port}" and n.get("healthy") for n in nodes)
raise SystemExit(0 if ok else 1)
PYEOF
}

# 0. ZERO-DISRUPTION fast pre-check (runs BEFORE pausing keepalive or touching kernel!)
RESOLVED_SESS="$(resolve_active_session)"
ACTIVE_SESSION_NAME=""
ACTIVE_ENDPOINT=""
if [[ -n "${RESOLVED_SESS}" ]]; then
  ACTIVE_SESSION_NAME="${RESOLVED_SESS%%$'\t'*}"
  ACTIVE_ENDPOINT="${RESOLVED_SESS#*$'\t'}"
  if [[ -n "${ACTIVE_SESSION_NAME}" && "${ACTIVE_SESSION_NAME}" != "${SESSION}" ]]; then
    log "Auto-adopting single active session '${ACTIVE_SESSION_NAME}' (configured: '${SESSION}')."
    SESSION="${ACTIVE_SESSION_NAME}"
  fi
fi
if [[ "${SKIP_IF_SERVING}" -eq 1 ]]; then
  if [[ -z "${ACTIVE_ENDPOINT}" ]]; then
    # No active Colab VM (e.g. nightly provisioner is currently allocating a new GPU)
    exit 0
  fi
  PREV_ENDPOINT="$(tr -d '\r\n ' < "${ENDPOINT_FILE}" 2>/dev/null || true)"
  PREV_PORT="$(tr -d '\r\n ' < "${PORT_FILE}" 2>/dev/null || true)"
  if [[ -n "${PREV_ENDPOINT}" && "${ACTIVE_ENDPOINT}" == "${PREV_ENDPOINT}" && -n "${PREV_PORT}" ]]; then
    if gateway_port_healthy "${PREV_PORT}"; then
      # Already deployed & healthy in gateway — silent fast-exit with ZERO kernel/keepalive impact
      exit 0
    fi
    log "Endpoint ${ACTIVE_ENDPOINT} matched previous deploy, but 127.0.0.1:${PREV_PORT} is not healthy in gateway; inspecting VM..."
  else
    log "New Colab VM detected (active=${ACTIVE_ENDPOINT}, previous=${PREV_ENDPOINT:-none}); starting auto-deploy..."
  fi
fi

log "=== Linux Auto-Deploy -> dreammeet-gateway (session=${SESSION}, endpoint=${ACTIVE_ENDPOINT:-?}, colab=${COLAB_EXE}) ==="

# 1. Optional pause of local keepalive so its tail -F does not race with deploy
if [[ -n "${STOP_KEEPALIVE_CMD}" ]]; then
  log "Pausing keepalive before deploy: ${STOP_KEEPALIVE_CMD}"
  bash -c "${STOP_KEEPALIVE_CMD}" || true
  KEEPALIVE_STOPPED=1
  sleep 2
fi

# 2. Check current kernel state; free BUSY tail -F kernel via restart-kernel (keeps VM & detached procs intact)
STATUS_OUT="$("${COLAB_BASE[@]}" status -s "${SESSION}" 2>&1 || true)"
log "Colab status: $(echo "${STATUS_OUT}" | tr '\n' ' ' | cut -c1-180)"
if echo "${STATUS_OUT}" | grep -qiE "Status:[[:space:]]*BUSY"; then
  if [[ "${AUTO_RESTART_KERNEL}" -eq 1 ]]; then
    log "Kernel is BUSY (likely keepalive tail -F); restarting Jupyter kernel to free exec channel..."
    "${COLAB_BASE[@]}" restart-kernel -s "${SESSION}" || true
    sleep 3
  else
    log "[WARN] Kernel is BUSY and --no-restart-kernel was set; colab exec may queue."
  fi
fi

# 3. Optional in-VM check if llama-server + sg-tunnel are already running & healthy on this VM
if [[ "${SKIP_IF_SERVING}" -eq 1 ]]; then
  CHECK_RC=0
  CHECK_OUT="$("${COLAB_BASE[@]}" exec -s "${SESSION}" --timeout 25 <<'PYEOF' 2>&1 || CHECK_RC=$?
import urllib.request, pathlib
ok_llm = False
try:
    with urllib.request.urlopen("http://127.0.0.1:18080/health", timeout=3) as r:
        ok_llm = (r.status == 200)
except Exception:
    pass
port = pathlib.Path("/content/sg-tunnel.port").read_text().strip() if pathlib.Path("/content/sg-tunnel.port").exists() else ""
print(f"SERVING_CHECK llm={ok_llm} port={port}")
PYEOF
)"
  if [[ "${CHECK_RC}" -eq 0 ]] && echo "${CHECK_OUT}" | grep -q "SERVING_CHECK llm=True"; then
    LIVE_PORT="$(echo "${CHECK_OUT}" | sed -n 's/.*port=\([0-9][0-9]*\).*/\1/p' | tail -n 1)"
    if [[ -n "${LIVE_PORT}" ]] && gateway_port_healthy "${LIVE_PORT}"; then
      echo "${LIVE_PORT}" > "${PORT_FILE}"
      [[ -n "${ACTIVE_ENDPOINT}" ]] && echo "${ACTIVE_ENDPOINT}" > "${ENDPOINT_FILE}"
      log "SKIP deploy: llama-server & gateway port ${LIVE_PORT} are already healthy on ${SESSION}."
      exit 0
    fi
    log "llama-server healthy in VM, but gateway tunnel port (${LIVE_PORT:-none}) not healthy; re-running deploy to restore tunnel."
  fi
fi

# Helper: detect owning Colab Google account email (best-effort, non-fatal)
get_colab_account() {
  local py_bin
  py_bin="$(head -n1 "${COLAB_EXE}" 2>/dev/null | sed 's/^#!//' | awk '{print $1}')"
  [[ -x "${py_bin}" ]] || return 0
  "${py_bin}" - <<'PYEOF' 2>/dev/null || true
from colab_cli import auth as ca
sess = ca.get_credentials()
u = sess.get("https://www.googleapis.com/oauth2/v2/userinfo", timeout=10).json()
print((u.get("email") or "").strip())
PYEOF
}

# 4. Prepare config.json (enforces 768K q8_0 KV + parallel=3 + safe_kv_pool + 18100-18199 pool + colab_account)
COLAB_ACCOUNT_EMAIL="$(get_colab_account || true)"
TMP_CFG="$(mktemp /tmp/qwen4-deploy-cfg.XXXXXX.json)"
python3 - "${CONFIG_JSON}" "${TMP_CFG}" "${GATEWAY_URL}" "${COLAB_ACCOUNT_EMAIL}" "$(hostname)" <<'PYEOF'
import json, os, sys
src_p, dst_p, gw_url, acct, host_lbl = sys.argv[1:6]
if os.path.exists(src_p):
    data = json.load(open(src_p, encoding="utf-8-sig"))
else:
    data = {
        "sg_fixed_url": gw_url,
        "sg_tunnel_host": os.environ.get("SG_TUNNEL_HOST", "YOUR_VPS_IP"),
        "sg_tunnel_user": "colabtun",
        "sg_tunnel_port": 18080,
        "sg_tunnel_port_pool": "18100-18199",
        "local_port": 18080,
        "model_alias": "Qwen4-35B-A3B-Uncensored",
        "deploy": {
            "kv_type": "q8_0",
            "ctx_size": 0,
            "ctx_per_slot": 262144,
            "parallel": 3,
            "safe_kv_pool": True,
        },
    }
if acct:
    data["colab_account"] = acct
data.setdefault("node_label", host_lbl)
open(dst_p, "w", encoding="utf-8").write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
PYEOF
UPLOAD_CFG="${TMP_CFG}"

# 5. Upload deployment assets to Colab /content/
log "[1/4] Uploading API key, tunnel key/script, config.json, and deploy_qwen4.py..."
"${COLAB_BASE[@]}" upload -s "${SESSION}" "${API_KEY_FILE}" /content/qwen4_api_key.txt
"${COLAB_BASE[@]}" upload -s "${SESSION}" "${UPLOAD_CFG}" /content/config.json
"${COLAB_BASE[@]}" upload -s "${SESSION}" "${TUNNEL_KEY}" /content/.colab_sg_tunnel_ed25519
"${COLAB_BASE[@]}" upload -s "${SESSION}" "${KNOWN_HOSTS}" /content/.sg_known_hosts
"${COLAB_BASE[@]}" upload -s "${SESSION}" "${TUNNEL_SCRIPT}" /content/start_sg_tunnel.sh
"${COLAB_BASE[@]}" upload -s "${SESSION}" "${DEPLOY_SCRIPT}" /content/deploy_qwen4.py

# 6. Run headless deploy_qwen4.py (builds llama-server, downloads model, starts server + dynamic tunnel)
DEPLOY_LOG="${STATE_DIR}/deploy.log"
log "[2/4] Running deploy_qwen4.py inside ${SESSION} (first run ~5-8 min; log -> ${DEPLOY_LOG})..."
"${COLAB_BASE[@]}" exec -s "${SESSION}" --timeout "${DEPLOY_TIMEOUT}" -f "${DEPLOY_SCRIPT}" | tee "${DEPLOY_LOG}"

# 7. Download deploy_result.json and claimed remote tunnel port
log "[3/4] Downloading deploy_result.json and claimed tunnel port..."
"${COLAB_BASE[@]}" download -s "${SESSION}" /content/deploy_result.json "${STATE_DIR}/deploy_result.json" || true
"${COLAB_BASE[@]}" download -s "${SESSION}" /content/sg-tunnel.port "${PORT_FILE}" || true
CLAIMED_PORT="$(tr -d '\r\n ' < "${PORT_FILE}" 2>/dev/null || echo '')"
if [[ -z "${ACTIVE_ENDPOINT}" ]]; then
  ACTIVE_ENDPOINT="$(get_active_endpoint)"
fi
[[ -n "${ACTIVE_ENDPOINT}" ]] && echo "${ACTIVE_ENDPOINT}" > "${ENDPOINT_FILE}"
log "Claimed VPS tunnel port: ${CLAIMED_PORT:-unknown} (endpoint=${ACTIVE_ENDPOINT:-?})"

# 8. Verify new node appears healthy in dreammeet-gateway
log "[4/4] Verifying node registration on ${GATEWAY_URL}/_gateway/status ..."
REGISTERED=0
for attempt in 1 2 3 4; do
  GW_JSON="$(curl -fsS --max-time 10 -H "Authorization: Bearer ${API_KEY}" "${GATEWAY_URL}/_gateway/status" 2>/dev/null || true)"
  if [[ -n "${GW_JSON}" ]]; then
    if GW_JSON="${GW_JSON}" python3 - "${CLAIMED_PORT}" <<'PYEOF'; then
import json, os, sys
port = sys.argv[1].strip()
data = json.loads(os.environ["GW_JSON"])
nodes = data.get("nodes") or []
healthy = [n for n in nodes if n.get("healthy")]
print(f"Gateway healthy_nodes={data.get('healthy_nodes')} total={data.get('total_discovered_nodes')}")
for n in nodes:
    print(f"  - {n.get('id')} healthy={n.get('healthy')} slots={n.get('slots_busy')}/{n.get('slots_total')} models={n.get('models')}")
if port:
    ok = any(n.get("id") == f"127.0.0.1:{port}" and n.get("healthy") for n in nodes)
    raise SystemExit(0 if ok else 1)
raise SystemExit(0 if healthy else 1)
PYEOF
      REGISTERED=1
      break
    fi
  fi
  sleep 4
done

if [[ "${REGISTERED}" -eq 1 ]]; then
  log "SUCCESS: ${SESSION} (${ACTIVE_ENDPOINT:-?}) is live and registered in dreammeet-gateway (port=${CLAIMED_PORT:-?})!"
else
  log "[WARN] Deploy finished, but node 127.0.0.1:${CLAIMED_PORT:-?} was not yet marked healthy in gateway status; check /content/sg-tunnel.log."
fi
