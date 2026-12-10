#!/usr/bin/env bash
set -euo pipefail

# Linux mid-day Colab reclaim auto-recovery guard.
#
# Designed to run periodically via cron with flock, e.g.:
#   */3 * * * * /usr/bin/flock -n /tmp/qwen4-ensure-provision.lock \
#     bash /root/qwen4-deploy/linux_ensure_provision.sh \
#     --colab-exe /root/.local/bin/colab \
#     --prov-state-dir /root/colab-gpu-provisioner/state \
#     --prov-cmd "cd /root/Qwen4保活 && ./colab_svc.sh pv-start" \
#     >> /root/qwen4-deploy/state/reclaim-watchdog.log 2>&1
#
# Behavior (100% read-only & non-disruptive while any Colab session is alive):
#   1. Respects manual opt-out sentinel (${STATE_DIR}/NO_AUTO_PROVISION) and
#      provisioner manual STOP file (${PROV_STATE_DIR}/STOP).
#   2. Skips silently if linux_auto_deploy.sh or colab_provisioner.py is already running.
#   3. Respects terminal provisioner states in ${PROV_STATE_DIR}/status.json:
#      - stopped_by_user: do not auto-restart until next scheduled/manual start.
#      - blocked_* (auth / verification / balance / entitlement): never auto-retry.
#   4. Queries `colab --no-public-api --auth <auth> sessions` (timeout 30s):
#      - On command error / timeout: fail-safe exit 0 (never false-trigger).
#      - On >=1 active session: reset empty streak to 0 and exit 0 silently.
#      - On 0 active sessions for --threshold consecutive checks (default 2):
#        logs the reclaim event and invokes --prov-cmd to restart provisioning.
#        Once a new GPU is allocated, the existing */5 linux_auto_deploy.sh cron
#        deploys llama-server, joins the gateway, and resumes keepalive automatically.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

COLAB_EXE="${COLAB_EXE:-}"
COLAB_AUTH="${COLAB_AUTH:-oauth2}"
STATE_DIR="${SCRIPT_DIR}/state"
PROV_STATE_DIR="${PROV_STATE_DIR:-/root/colab-gpu-provisioner/state}"
DEPLOY_LOCK="/tmp/qwen4-auto-deploy.lock"
PROV_CMD=""
THRESHOLD=2
DRY_RUN=0
VERBOSE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --colab-exe) COLAB_EXE="$2"; shift 2 ;;
    --auth) COLAB_AUTH="$2"; shift 2 ;;
    --state-dir) STATE_DIR="$2"; shift 2 ;;
    --prov-state-dir) PROV_STATE_DIR="$2"; shift 2 ;;
    --deploy-lock) DEPLOY_LOCK="$2"; shift 2 ;;
    --prov-cmd) PROV_CMD="$2"; shift 2 ;;
    --threshold) THRESHOLD="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --verbose) VERBOSE=1; shift ;;
    -h|--help)
      sed -n '4,29p' "$0"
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

vlog() {
  if [[ "${VERBOSE}" -eq 1 ]]; then
    log "$@"
  fi
}

if [[ -z "${COLAB_EXE}" ]]; then
  if command -v colab >/dev/null 2>&1; then
    COLAB_EXE="$(command -v colab)"
  elif [[ -x "${HOME}/.local/bin/colab" ]]; then
    COLAB_EXE="${HOME}/.local/bin/colab"
  else
    log "[ERROR] colab CLI not found in PATH or ~/.local/bin/colab."
    exit 1
  fi
fi

if [[ -z "${PROV_CMD}" ]]; then
  log "[ERROR] --prov-cmd is required."
  exit 2
fi

mkdir -p "${STATE_DIR}"
STREAK_FILE="${STATE_DIR}/empty_sessions_streak"
BLOCKED_NOTICE_FILE="${STATE_DIR}/reclaim_blocked_notice.ts"
OPT_OUT_FILE="${STATE_DIR}/NO_AUTO_PROVISION"

reset_streak() {
  printf '0\n' > "${STREAK_FILE}"
}

# 1. Manual opt-out check
if [[ -f "${OPT_OUT_FILE}" ]]; then
  vlog "SKIP: opt-out sentinel exists (${OPT_OUT_FILE})."
  exit 0
fi

if [[ -f "${PROV_STATE_DIR}/STOP" ]]; then
  vlog "SKIP: provisioner STOP sentinel exists (${PROV_STATE_DIR}/STOP)."
  exit 0
fi

# 2. Skip if auto-deploy is actively running (do not reset streak on coincidental 1s cron tick collision)
if [[ -e "${DEPLOY_LOCK}" ]]; then
  if ! /usr/bin/flock -n "${DEPLOY_LOCK}" true 2>/dev/null; then
    vlog "SKIP: linux_auto_deploy.sh holds ${DEPLOY_LOCK}."
    exit 0
  fi
fi

# 3. Skip if provisioner is already running
if [[ -f "${PROV_STATE_DIR}/provisioner.pid" ]]; then
  PROV_PID="$(tr -d '\r\n ' < "${PROV_STATE_DIR}/provisioner.pid" 2>/dev/null || true)"
  if [[ -n "${PROV_PID}" && "${PROV_PID}" =~ ^[0-9]+$ ]] && kill -0 "${PROV_PID}" 2>/dev/null; then
    reset_streak
    vlog "SKIP: provisioner already running (PID ${PROV_PID})."
    exit 0
  fi
fi

if pgrep -f 'python[0-9.]* .*colab_provision(er)?\.py' >/dev/null 2>&1; then
  reset_streak
  vlog "SKIP: colab_provision(er).py process is active."
  exit 0
fi

# 4. Inspect provisioner status.json to respect manual stop or hard blocks
LAST_STATE="unknown"
STATUS_JSON="${PROV_STATE_DIR}/status.json"
if [[ -f "${STATUS_JSON}" ]]; then
  LAST_STATE="$(python3 - "${STATUS_JSON}" <<'PYEOF' 2>/dev/null || echo "unknown"
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8-sig"))
    print(str(d.get("state") or "unknown").strip())
except Exception:
    print("unknown")
PYEOF
)"
fi

if [[ "${LAST_STATE}" == "stopped_by_user" ]]; then
  vlog "SKIP: provisioner state is stopped_by_user (respecting manual stop)."
  exit 0
fi

if [[ "${LAST_STATE}" == blocked_* ]]; then
  NOW_TS="$(date +%s)"
  LAST_TS=0
  if [[ -f "${BLOCKED_NOTICE_FILE}" ]]; then
    LAST_TS="$(tr -d '\r\n ' < "${BLOCKED_NOTICE_FILE}" 2>/dev/null || echo 0)"
  fi
  if [[ ! "${LAST_TS}" =~ ^[0-9]+$ ]]; then LAST_TS=0; fi
  if (( NOW_TS - LAST_TS >= 21600 )); then
    log "[WARN] Provisioner last state is '${LAST_STATE}'; skipping auto-restart (manual intervention required)."
    printf '%s\n' "${NOW_TS}" > "${BLOCKED_NOTICE_FILE}"
  else
    vlog "SKIP: provisioner state is '${LAST_STATE}' (warning already logged recently)."
  fi
  exit 0
fi

# 5. Read-only `colab sessions` check (fail-safe on transient errors/timeouts)
SESS_RC=0
SESS_OUT="$(timeout 30 "${COLAB_EXE}" --no-public-api --auth "${COLAB_AUTH}" sessions 2>&1)" || SESS_RC=$?
if [[ "${SESS_RC}" -ne 0 ]]; then
  log "[WARN] colab sessions failed (rc=${SESS_RC}); fail-safe skip without changing streak: $(printf '%s' "${SESS_OUT}" | tr '\n' ' ' | cut -c1-180)"
  exit 0
fi

ACTIVE_INFO="$(SESS_OUT="${SESS_OUT}" python3 - <<'PYEOF'
import os, re
text = os.environ.get("SESS_OUT", "")
pat = re.compile(r"\[([^\]]+)\]\s+(\S+)\s*\|\s*Hardware:\s*([A-Za-z0-9_]+)")
matches = [m.groups() for line in text.splitlines() if (m := pat.match(line.strip()))]
if matches:
    print(f"COUNT={len(matches)} FIRST={matches[0][0]}:{matches[0][1]}:{matches[0][2]}")
else:
    print("COUNT=0")
PYEOF
)"

if [[ "${ACTIVE_INFO}" != "COUNT=0" ]]; then
  reset_streak
  rm -f "${BLOCKED_NOTICE_FILE}" 2>/dev/null || true
  vlog "OK: active Colab session present (${ACTIVE_INFO}); streak reset to 0."
  exit 0
fi

# 6. Confirmed 0 active sessions -> increment consecutive empty streak
PREV_STREAK=0
if [[ -f "${STREAK_FILE}" ]]; then
  PREV_STREAK="$(tr -d '\r\n ' < "${STREAK_FILE}" 2>/dev/null || echo 0)"
fi
if [[ ! "${PREV_STREAK}" =~ ^[0-9]+$ ]]; then
  PREV_STREAK=0
fi
NEW_STREAK=$(( PREV_STREAK + 1 ))
printf '%s\n' "${NEW_STREAK}" > "${STREAK_FILE}"

if (( NEW_STREAK < THRESHOLD )); then
  log "[INFO] No active Colab sessions detected (streak ${NEW_STREAK}/${THRESHOLD}, last_state=${LAST_STATE}); awaiting confirmation."
  exit 0
fi

log "[RECOVER] Confirmed 0 active Colab sessions for ${NEW_STREAK}/${THRESHOLD} consecutive checks (last_state=${LAST_STATE}); instance appears reclaimed!"
if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "[DRY-RUN] Would execute: ${PROV_CMD}"
  exit 0
fi

reset_streak
log "[RECOVER] Triggering provisioner: ${PROV_CMD}"
bash -c "${PROV_CMD}"
RC=$?
log "[RECOVER] Provisioner trigger finished (rc=${RC})."
exit "${RC}"
