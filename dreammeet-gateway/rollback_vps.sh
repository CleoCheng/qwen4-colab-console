#!/usr/bin/env bash
set -euo pipefail

# Roll back dreammeet-gateway to the previous single-port 18080 Nginx + SSH setup.

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "[ERROR] Please run as root (e.g. sudo bash rollback_vps.sh [backup_dir])." >&2
  exit 1
fi

BACKUP_ROOT="/var/backups/dreammeet-gateway"
BACKUP_DIR="${1:-}"
if [[ -z "${BACKUP_DIR}" ]]; then
  if [[ -f "${BACKUP_ROOT}/LATEST" ]]; then
    BACKUP_DIR="$(cat "${BACKUP_ROOT}/LATEST")"
  fi
fi

if [[ -z "${BACKUP_DIR}" || ! -d "${BACKUP_DIR}" ]]; then
  echo "[ERROR] Backup directory not found. Available backups:" >&2
  ls -la "${BACKUP_ROOT}" 2>/dev/null || true
  exit 1
fi

NGINX_CONF="/etc/nginx/nginx.conf"
SSHD_DROPIN="/etc/ssh/sshd_config.d/99-colabtun.conf"
AUTH_KEYS="/home/colabtun/.ssh/authorized_keys"

echo "=== Rolling back from ${BACKUP_DIR} ==="
if [[ -f "${BACKUP_DIR}/nginx.conf" ]]; then
  cp -a "${BACKUP_DIR}/nginx.conf" "${NGINX_CONF}"
  nginx -t && systemctl reload nginx
  echo "  restored & reloaded nginx"
fi

if [[ -f "${BACKUP_DIR}/99-colabtun.conf" ]]; then
  cp -a "${BACKUP_DIR}/99-colabtun.conf" "${SSHD_DROPIN}"
fi
if [[ -f "${BACKUP_DIR}/authorized_keys" ]]; then
  cp -a "${BACKUP_DIR}/authorized_keys" "${AUTH_KEYS}"
  chown colabtun:colabtun "${AUTH_KEYS}" 2>/dev/null || true
  chmod 0600 "${AUTH_KEYS}"
fi
if sshd -t; then
  systemctl reload ssh 2>/dev/null || systemctl reload sshd
  echo "  restored & reloaded sshd"
fi

if systemctl list-unit-files | grep -q '^dreammeet-gateway\.service'; then
  systemctl disable --now dreammeet-gateway.service || true
  echo "  stopped & disabled dreammeet-gateway.service"
fi

echo "Rollback complete."
