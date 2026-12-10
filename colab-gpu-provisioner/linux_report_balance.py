#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Report live Google Colab account CU balance & hourly consumption rate to the gateway.

Runs on any Linux controller host holding google-colab-cli OAuth2 credentials
(e.g., via 1-minute flock cron):

    * * * * * /usr/bin/flock -n /tmp/qwen4-report-balance.lock \
      /root/.local/share/uv/tools/google-colab-cli/bin/python \
      /root/qwen4-deploy/linux_report_balance.py \
      --gateway-url https://your-gateway.example.com/qwen \
      --api-key-file /root/qwen4-deploy/state/fixed_api_key.txt \
      >> /root/qwen4-deploy/state/balance-reporter.log 2>&1

Design:
- Silent on normal success (zero log spam in cron).
- Caches account email locally (refreshed every 6h) to minimize Google userinfo calls.
- Queries live `ccu-info?authuser=0` every run (~0.3s) and POSTs account-scoped
  balance metadata (`account`, `balance_cu`, `consumption_rate_hourly`,
  `balance_updated_at`) to `<gateway_url>/_gateway/node_meta`.
- Gateway automatically propagates the live balance to all online nodes owned by
  that account (regardless of which dynamic tunnel port they claimed) without
  ever colliding with other accounts' nodes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _read_email_cache(cache_path: Path, ttl_s: float = 21600.0) -> str:
    if not cache_path.exists():
        return ""
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            email = str(data.get("email") or "").strip()
            fetched_at = float(data.get("fetched_at") or 0.0)
            if email and (time.time() - fetched_at) < ttl_s:
                return email
    except (OSError, ValueError):
        pass
    return ""


def _write_email_cache(cache_path: Path, email: str) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({"email": email, "fetched_at": round(time.time(), 1)}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def fetch_colab_balance(cache_path: Path, account_override: str = "", timeout_s: float = 15.0) -> dict[str, Any]:
    from colab_cli import auth as ca  # type: ignore[import-not-found]

    sess = ca.get_credentials()
    email = account_override.strip() or _read_email_cache(cache_path)
    if not email:
        r_u = sess.get("https://www.googleapis.com/oauth2/v2/userinfo", timeout=timeout_s)
        r_u.raise_for_status()
        u = r_u.json()
        email = str(u.get("email") or "").strip()
        if email:
            _write_email_cache(cache_path, email)

    r = sess.get(
        "https://colab.research.google.com/tun/m/ccu-info?authuser=0",
        headers={"Accept": "application/json", "X-Colab-Client-Agent": "colab-cli"},
        timeout=timeout_s,
    )
    r.raise_for_status()
    txt = r.text
    if txt.startswith(")]}'"):
        txt = txt.split("\n", 1)[1] if "\n" in txt else txt[4:]
    data = json.loads(txt)
    if not isinstance(data, dict) or "currentBalance" not in data:
        raise ValueError(f"Unexpected ccu-info payload: {str(data)[:160]}")

    out: dict[str, Any] = {
        "account": email,
        "balance_cu": round(float(data["currentBalance"]), 2),
        "balance_updated_at": round(time.time(), 1),
    }
    if "consumptionRateHourly" in data and data["consumptionRateHourly"] is not None:
        out["consumption_rate_hourly"] = round(float(data["consumptionRateHourly"]), 2)
    return out


def push_to_gateway(gateway_url: str, api_key: str, payload: dict[str, Any], timeout_s: float = 10.0) -> tuple[int, str]:
    url = gateway_url.rstrip("/") + "/_gateway/node_meta"
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
    # Bypass local HTTP proxy for direct VPS gateway push
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="ignore")[:300]


def main() -> int:
    ap = argparse.ArgumentParser(description="Push live Colab CU balance to gateway /_gateway/node_meta.")
    ap.add_argument("--gateway-url", default=os.environ.get("SG_TUNNEL_PUBLIC_URL", ""), help="Gateway base URL (e.g. https://gateway.example.com/qwen)")
    ap.add_argument("--api-key-file", default="", help="Path to gateway API key text file")
    ap.add_argument("--api-key", default=os.environ.get("GATEWAY_API_KEY", ""), help="Gateway API key string")
    ap.add_argument("--account", default="", help="Optional explicit Colab account email override")
    ap.add_argument("--state-dir", default="", help="Directory for lightweight email cache")
    ap.add_argument("--verbose", action="store_true", help="Print status even on success")
    args = ap.parse_args()

    gw_url = str(args.gateway_url or "").strip().rstrip("/")
    if not gw_url:
        _log("[ERROR] --gateway-url is required.")
        return 2

    api_key = str(args.api_key or "").strip()
    if not api_key and args.api_key_file:
        p = Path(args.api_key_file)
        if p.exists():
            api_key = p.read_text(encoding="utf-8-sig").strip()

    state_dir = Path(args.state_dir) if args.state_dir else (Path(__file__).resolve().parent / "state")
    cache_path = state_dir / "account_email_cache.json"

    try:
        info = fetch_colab_balance(cache_path, account_override=args.account)
    except Exception as exc:
        _log(f"[WARN] Failed to fetch Colab CU balance: {type(exc).__name__}: {exc}")
        return 1

    if not info.get("account"):
        _log("[WARN] Could not resolve Colab account email; skipping gateway push.")
        return 1

    payload = {
        "account": info["account"],
        "runtime": {
            "account": info["account"],
            "balance_cu": info["balance_cu"],
            "balance_updated_at": info["balance_updated_at"],
            **({"consumption_rate_hourly": info["consumption_rate_hourly"]} if "consumption_rate_hourly" in info else {}),
        },
    }
    try:
        status, body = push_to_gateway(gw_url, api_key, payload)
    except Exception as exc:
        _log(f"[WARN] Failed to push balance to gateway: {type(exc).__name__}: {exc}")
        return 1

    if status != 200:
        _log(f"[WARN] Gateway rejected balance push (HTTP {status}): {body[:200]}")
        return 1

    if args.verbose:
        rate = info.get("consumption_rate_hourly")
        rate_s = f", rate={rate} CU/h" if rate is not None else ""
        _log(f"OK pushed balance for {info['account']}: {info['balance_cu']} CU{rate_s} -> {body[:200]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
