"""Idempotently add or update `Colab G4 Qwen4-35B` in CC Switch for Claude Code, Claude Desktop, and Codex.

Reads endpoint URLs and API key from state/deploy_result.json.
Creates an online SQLite backup (WAL-safe) before writing and preserves `is_current`
so existing active providers are never hijacked unexpectedly.
"""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import time
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parent
CONFIG_JSON = pathlib.Path(os.environ.get("QWEN4_DEPLOY_CONFIG_JSON") or (ROOT / "config.json"))
DEPLOY_JSON = pathlib.Path(os.environ.get("QWEN4_DEPLOY_RESULT_JSON") or (ROOT / "state" / "deploy_result.json"))
CC_DIR = pathlib.Path.home() / ".cc-switch"
DB_PATH = CC_DIR / "cc-switch.db"
BACKUP_DIR = CC_DIR / "backups"

CLAUDE_ID = "colab-g4-qwen4-claude"
CLAUDE_DESKTOP_ID = "colab-g4-qwen4-claude-desktop"
CODEX_ID = "colab-g4-qwen4-codex"
DISPLAY_NAME = "Colab G4 Qwen4-35B"
CLAUDE_DESKTOP_SLOTS = (
    "claude-sonnet-5",
    "claude-opus-5",
    "claude-fable-5",
    "claude-haiku-4-5",
)


def online_backup(src_path: pathlib.Path, dst_path: pathlib.Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=15) as src:
        with sqlite3.connect(str(dst_path), timeout=15) as dst:
            src.backup(dst)


def main() -> int:
    cfg = {}
    if CONFIG_JSON.exists():
        try:
            cfg = json.loads(CONFIG_JSON.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            cfg = {}
    deploy = json.loads(DEPLOY_JSON.read_text(encoding="utf-8-sig"))
    api_key = deploy["api_key"].strip()
    model = deploy.get("model_alias") or cfg.get("model_alias", "Qwen4-35B-A3B-Uncensored")
    ctx_size = int(deploy.get("ctx_size") or 786432)
    ctx_per_slot = int(deploy.get("ctx_per_slot") or deploy.get("ctx_size") or 262144)
    parallel = int(deploy.get("parallel") or 3)
    kv_type = str(deploy.get("kv_type") or "q8_0").upper()
    deploy_cfg = cfg.get("deploy") if isinstance(cfg.get("deploy"), dict) else {}
    compact_cfg = int(deploy_cfg.get("codex_auto_compact_limit") or 0)
    auto_compact = compact_cfg if compact_cfg > 0 else min(int(ctx_per_slot * 0.5), 131072)

    gw_enabled = cfg.get("gateway_enabled")
    if gw_enabled is None:
        gw_enabled = bool(deploy.get("sg_fixed_url") or cfg.get("sg_fixed_url"))
    sg_base = (deploy.get("sg_fixed_url") or cfg.get("sg_fixed_url") or "").rstrip("/") if gw_enabled else ""
    cf_base = (deploy.get("cloudflare_url") or deploy.get("public_url") or "").rstrip("/")
    primary_base = sg_base or cf_base
    if not primary_base:
        raise RuntimeError("No gateway URL or Cloudflare URL found in deploy_result.json")

    ts_label = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = BACKUP_DIR / f"cc-switch.pre-colab-qwen4-{ts_label}.db"
    online_backup(DB_PATH, backup_path)
    print(f"Backup created: {backup_path} ({backup_path.stat().st_size} bytes)")

    now_ms = int(time.time() * 1000)
    endpoint_note = f"Fixed gateway: {primary_base}" if sg_base else f"Standalone tunnel: {primary_base}"
    notes = (
        f"Colab G4 (RTX PRO 6000 96GB) {model} Q8_0 + MTP | "
        f"{ctx_per_slot // 1024}K/slot ({ctx_size // 1024}K unified {kv_type} KV, {parallel} slots, "
        f"auto-compact {auto_compact // 1024}K, 64G RAM cache) | "
        f"{endpoint_note}"
    )

    claude_cfg = {
        "effortLevel": "high",
        "env": {
            "ANTHROPIC_BASE_URL": primary_base,
            "ANTHROPIC_AUTH_TOKEN": api_key,
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": model,
            "ANTHROPIC_DEFAULT_FABLE_MODEL": model,
            "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME": model,
            "CLAUDE_CODE_SUBAGENT_MODEL": model,
            "CLAUDE_CODE_EFFORT_LEVEL": "high",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "32768",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(auto_compact),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_AUTO_MODE_SERVER": "0",
        },
    }
    claude_meta = {
        "commonConfigEnabled": True,
        "endpointAutoSelect": True,
        "apiFormat": "anthropic",
    }
    supports_1m = ctx_per_slot >= 1_000_000
    claude_desktop_meta = {
        "commonConfigEnabled": True,
        "claudeDesktopMode": "proxy",
        "claudeDesktopModelRoutes": {
            slot: {
                "model": model,
                "labelOverride": model,
                "supports1m": supports_1m,
            }
            for slot in CLAUDE_DESKTOP_SLOTS
        },
        "endpointAutoSelect": True,
        "apiFormat": "anthropic",
    }

    codex_toml = (
        f'model = "{model}"\n'
        'model_reasoning_effort = "high"\n'
        "disable_response_storage = true\n"
        'web_search = "disabled"\n'
        f"model_context_window = {ctx_per_slot}\n"
        f"model_auto_compact_token_limit = {auto_compact}\n"
        'model_provider = "custom"\n'
        "\n"
        "[agents]\n"
        f'default_subagent_model = "{model}"\n'
        'default_subagent_reasoning_effort = "high"\n'
        "\n"
        "[model_providers]\n"
        "\n"
        "[model_providers.custom]\n"
        'name = "Colab G4 Qwen4"\n'
        f'base_url = "{primary_base}/v1"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = true\n"
    )
    codex_cfg = {
        "auth": {"OPENAI_API_KEY": api_key},
        "config": codex_toml,
        "modelCatalog": {
            "models": [
                {
                    "model": model,
                    "displayName": f"{model} ({ctx_per_slot // 1024}K Q8_0)",
                    "contextWindow": ctx_per_slot,
                    "reasoningLevels": ["low", "high", "xhigh"],
                }
            ]
        },
    }
    codex_meta = {
        "commonConfigEnabled": True,
        "endpointAutoSelect": True,
        "apiFormat": "openai_responses",
    }

    rows = [
        (
            CLAUDE_ID,
            "claude",
            DISPLAY_NAME,
            json.dumps(claude_cfg, ensure_ascii=False),
            primary_base,
            "custom",
            now_ms,
            notes,
            json.dumps(claude_meta, ensure_ascii=False),
            [u for u in (primary_base, cf_base) if u],
        ),
        (
            CLAUDE_DESKTOP_ID,
            "claude-desktop",
            DISPLAY_NAME,
            json.dumps(claude_cfg, ensure_ascii=False),
            primary_base,
            "custom",
            now_ms,
            notes,
            json.dumps(claude_desktop_meta, ensure_ascii=False),
            [u for u in (primary_base, cf_base) if u],
        ),
        (
            CODEX_ID,
            "codex",
            DISPLAY_NAME,
            json.dumps(codex_cfg, ensure_ascii=False),
            f"{primary_base}/v1",
            "custom",
            now_ms,
            notes,
            json.dumps(codex_meta, ensure_ascii=False),
            [f"{u}/v1" for u in (primary_base, cf_base) if u],
        ),
    ]

    with sqlite3.connect(str(DB_PATH), timeout=15) as conn:
        cur = conn.cursor()
        for pid, app, name, scfg, site, cat, created, r_notes, meta, endpoints in rows:
            existing = cur.execute(
                "SELECT is_current, created_at FROM providers WHERE id=? AND app_type=?",
                (pid, app),
            ).fetchone()
            if existing:
                cur.execute(
                    """
                    UPDATE providers
                    SET name=?, settings_config=?, website_url=?, category=?, notes=?, meta=?
                    WHERE id=? AND app_type=?
                    """,
                    (name, scfg, site, cat, r_notes, meta, pid, app),
                )
                action = "UPDATED"
            else:
                cur.execute(
                    """
                    INSERT INTO providers (
                        id, app_type, name, settings_config, website_url, category,
                        created_at, sort_index, notes, icon, icon_color, meta,
                        is_current, in_failover_queue, cost_multiplier
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, ?, 0, 0, '1.0')
                    """,
                    (pid, app, name, scfg, site, cat, created, r_notes, meta),
                )
                action = "INSERTED"

            cur.execute("DELETE FROM provider_endpoints WHERE provider_id=? AND app_type=?", (pid, app))
            for ep in dict.fromkeys(endpoints):
                cur.execute(
                    "INSERT INTO provider_endpoints (provider_id, app_type, url, added_at) VALUES (?, ?, ?, ?)",
                    (pid, app, ep, now_ms),
                )
            print(f"  [{app}] {action} id={pid} name={name!r} endpoints={list(dict.fromkeys(endpoints))}")

        conn.commit()

        # Verify integrity and exact inserted rows (no secrets printed)
        print("\n=== VERIFICATION ===")
        for pid, app in (
            (CLAUDE_ID, "claude"),
            (CLAUDE_DESKTOP_ID, "claude-desktop"),
            (CODEX_ID, "codex"),
        ):
            r = cur.execute(
                "SELECT id, app_type, name, category, website_url, is_current, cost_multiplier "
                "FROM providers WHERE id=? AND app_type=?",
                (pid, app),
            ).fetchone()
            eps = [
                e[0]
                for e in cur.execute(
                    "SELECT url FROM provider_endpoints WHERE provider_id=? AND app_type=? ORDER BY id",
                    (pid, app),
                ).fetchall()
            ]
            print(f"  ROW={r} | ENDPOINTS={eps}")
        ic = cur.execute("PRAGMA quick_check").fetchone()[0]
        print(f"  SQLITE quick_check={ic}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
