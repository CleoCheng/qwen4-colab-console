#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rolling multi-account GPU provisioning, pre-warming, auto-keepalive & drop-recovery scheduler.

Core guarantees:
1. Rolling pool selection: users choose an ordered subset of bound Google accounts.
2. Concurrency floor (`target_concurrent`): always maintains at least `target_concurrent`
   active instances in the rolling pool (subject to `auto_reprovision_on_drop` for drops).
3. Proactive pre-warming (`preempt_lead_hours`, default 2h before `default_reclaim_hours`
   default 12h, or before `max_runtime_hours` when set): starts provisioning the next
   standby account in rotation BEFORE an active instance expires so failover is seamless.
4. Optional per-account runtime cap (`max_runtime_hours`, 0 = unlimited until Colab reclaim):
   when reached, gracefully retires the expired instance ONLY once replacement keeps
   `target_concurrent` online (or immediately re-provisions if pool size <= target).
5. Easy-window forced rotation (`easy_window_enabled`, default `07:00-09:00,17:00-19:00` local
   time, `easy_window_target_count=0` follow target, `easy_window_min_hours=0.0` force-rotate):
   during off-peak windows when GPUs are easy to grab, online instances started before the
   current window proactively trigger fresh replacement grabs and retire the old instances ONLY
   after the fresh replacements finish deploying and pass health checks (resetting timer to 0h).
6. Independent master toggles for `auto_keepalive_enabled` and `auto_reprovision_on_drop`.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Optional

from app import paths as app_paths


def _now_str(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time()).strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


DEFAULT_EASY_WINDOW_TIMEZONE = "UTC+8"

DEFAULT_ROLLING_CONFIG: dict[str, Any] = {
    "enabled": False,
    "account_ids": [],
    "target_concurrent": 1,
    "max_runtime_hours": 0.0,       # 0 = 不限时，直到实例自动回收
    "default_reclaim_hours": 12.0,  # Colab 默认回收周期上限（小时）
    "preempt_lead_hours": 2.0,      # 到达回收/时长上限前提前 N 小时开始抢占下一账号
    "easy_window_enabled": True,    # 启用每日易抢窗口强制换新
    "easy_window_timezone": DEFAULT_EASY_WINDOW_TIMEZONE,  # 易抢时段所属时区（默认 UTC+8 北京时间）
    "easy_windows": "07:00-09:00,17:00-19:00",  # 应用默认易抢时段（默认北京时间，逗号分隔 HH:MM-HH:MM）
    "easy_window_target_count": 0,  # 易抢时段换新台数（0 = 跟随目标并发数全量换新；1..20 = 换新最老 N 台）
    "easy_window_min_hours": 0.0,   # 0 = 窗口内强制换新（本轮窗口开始前启动的实例全部直接抢新替旧）；>0 = 仅换新满 N 小时实例
    "parallel_race_enabled": True,  # 未达目标并发/需换新时全池空闲账号并行抢占，达标自动收口停抢
    "auto_keepalive_enabled": True,
    "auto_reprovision_on_drop": True,
    "auto_heal_anomalies": True,    # 异常巡检与自愈：在线未入池/部署失败空机自动重部署，多次失败止损停保活
}

_WINDOW_RANGE_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*[-~～]\s*(\d{1,2})(?::(\d{2}))?$")
_TZ_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)

_IANA_FIXED_OFFSET_MIN: dict[str, int] = {
    "utc": 0,
    "gmt": 0,
    "z": 0,
    "etc/utc": 0,
    "etc/gmt": 0,
    "asia/shanghai": 480,
    "asia/beijing": 480,
    "asia/chongqing": 480,
    "asia/hong_kong": 480,
    "asia/taipei": 480,
    "asia/singapore": 480,
    "asia/tokyo": 540,
    "asia/seoul": 540,
    "asia/bangkok": 420,
    "asia/jakarta": 420,
    "asia/ho_chi_minh": 420,
    "asia/kolkata": 330,
    "asia/calcutta": 330,
    "asia/dubai": 240,
    "europe/moscow": 180,
    "europe/london": 0,
    "europe/berlin": 60,
    "europe/paris": 60,
    "america/new_york": -300,
    "america/toronto": -300,
    "america/chicago": -360,
    "america/denver": -420,
    "america/los_angeles": -480,
    "america/vancouver": -480,
    "australia/sydney": 600,
    "pacific/auckland": 720,
}


def format_utc_offset(offset_minutes: int) -> str:
    sign = "+" if offset_minutes >= 0 else "-"
    a = abs(int(offset_minutes))
    h, m = a // 60, a % 60
    return f"UTC{sign}{h}" if m == 0 else f"UTC{sign}{h}:{m:02d}"


def parse_tz_offset_minutes(tz_spec: str) -> Optional[int]:
    """Parse a timezone spec into fixed UTC offset minutes, or None for 'local' / invalid."""
    raw = str(tz_spec or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if low in ("local", "system", "auto"):
        return None
    if low in _IANA_FIXED_OFFSET_MIN:
        return _IANA_FIXED_OFFSET_MIN[low]
    m = _TZ_OFFSET_RE.match(raw)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        h = int(m.group(2))
        mins = int(m.group(3) or 0)
        if 0 <= h <= 14 and 0 <= mins <= 59:
            total = sign * (h * 60 + mins)
            if -720 <= total <= 840:
                return total
    return None


def normalize_easy_window_timezone(tz_spec: Any) -> str:
    raw = str(tz_spec or "").strip()
    if not raw:
        return DEFAULT_EASY_WINDOW_TIMEZONE
    if raw.lower() in ("local", "system", "auto"):
        return "local"
    off = parse_tz_offset_minutes(raw)
    if off is None:
        return DEFAULT_EASY_WINDOW_TIMEZONE
    return format_utc_offset(off)


def tz_offset_minutes_at(tz_spec: str, ts: Optional[float] = None) -> int:
    """Return effective UTC offset in minutes for `tz_spec` at timestamp `ts`."""
    norm = normalize_easy_window_timezone(tz_spec)
    if norm == "local":
        dt_loc = datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone()
        off = dt_loc.utcoffset()
        return int(off.total_seconds() // 60) if off is not None else 0
    off_min = parse_tz_offset_minutes(norm)
    return int(off_min if off_min is not None else 480)


def resolve_tzinfo(tz_spec: str, ts: Optional[float] = None) -> tzinfo:
    """Resolve `tz_spec` into a pure-stdlib tzinfo (zero external tzdata dependency)."""
    norm = normalize_easy_window_timezone(tz_spec)
    if norm == "local":
        return datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone().tzinfo or timezone.utc
    return timezone(timedelta(minutes=tz_offset_minutes_at(norm, ts)))


def shift_easy_windows(spec: str, from_tz: str, to_tz: str, *, ref_ts: Optional[float] = None) -> str:
    """Convert HH:MM-HH:MM window ranges from `from_tz` to `to_tz` preserving exact wall-clock moments."""
    windows = parse_easy_windows(spec)
    if not windows:
        return str(spec or "").strip()
    delta = tz_offset_minutes_at(to_tz, ref_ts) - tz_offset_minutes_at(from_tz, ref_ts)
    if delta == 0:
        return format_easy_windows(windows)
    shifted: list[tuple[int, int]] = []
    for s_min, e_min in windows:
        ns = (s_min + delta) % 1440
        ne = (e_min + delta) % 1440
        if ne == 0 and ns > 0:
            ne = 1440
        shifted.append((ns, ne))
    return format_easy_windows(shifted)


def parse_easy_windows(spec: str) -> list[tuple[int, int]]:
    """Parse comma/semicolon-separated HH:MM-HH:MM ranges into [(start_min, end_min), ...]."""
    out: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for token in re.split(r"[,;，；]+", str(spec or "").strip()):
        tok = token.strip()
        if not tok:
            continue
        m = _WINDOW_RANGE_RE.match(tok)
        if not m:
            continue
        sh, sm = int(m.group(1)), int(m.group(2) or 0)
        eh, em = int(m.group(3)), int(m.group(4) or 0)
        if not (0 <= sh <= 23 and 0 <= sm <= 59):
            continue
        if not (0 <= eh <= 24 and 0 <= em <= 59):
            continue
        if eh == 24 and em != 0:
            continue
        s_min = sh * 60 + sm
        e_min = eh * 60 + em
        if s_min == e_min:
            continue
        pair = (s_min, e_min)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def format_easy_windows(windows: list[tuple[int, int]]) -> str:
    return ",".join(
        f"{s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}"
        for s, e in windows
    )


def match_easy_window_info(
    ts: float,
    spec: str,
    tz_spec: str = DEFAULT_EASY_WINDOW_TIMEZONE,
) -> Optional[tuple[str, float]]:
    """Return (canonical 'HH:MM-HH:MM', window_start_ts) if time at `ts` in `tz_spec` is inside a window."""
    windows = parse_easy_windows(spec)
    if not windows:
        return None
    tz = resolve_tzinfo(tz_spec, ts)
    dt = datetime.fromtimestamp(ts, tz=tz)
    cur_min = dt.hour * 60 + dt.minute
    day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    for s_min, e_min in windows:
        label = f"{s_min // 60:02d}:{s_min % 60:02d}-{e_min // 60:02d}:{e_min % 60:02d}"
        sh, sm = s_min // 60, s_min % 60
        if s_min < e_min:
            if s_min <= cur_min < e_min:
                win_start_dt = day_start.replace(hour=sh, minute=sm)
                return label, ts - (dt - win_start_dt).total_seconds()
        else:
            if cur_min >= s_min:
                win_start_dt = day_start.replace(hour=sh, minute=sm)
                return label, ts - (dt - win_start_dt).total_seconds()
            if cur_min < e_min:
                prev_day = day_start - timedelta(days=1)
                win_start_dt = prev_day.replace(hour=sh, minute=sm)
                return label, ts - (dt - win_start_dt).total_seconds()
    return None


def match_easy_window(ts: float, spec: str, tz_spec: str = DEFAULT_EASY_WINDOW_TIMEZONE) -> str:
    """Return canonical 'HH:MM-HH:MM' if time at `ts` in `tz_spec` falls in any configured window, else ''."""
    info = match_easy_window_info(ts, spec, tz_spec)
    return info[0] if info else ""

UNPOOLED_DEBOUNCE_S = 120.0
OFFLINE_KA_DEBOUNCE_S = 120.0
HEAL_DEPLOY_FAILED_COOLDOWN_S = 180.0
HEAL_UNPOOLED_COOLDOWN_S = 300.0
MAX_HEAL_ATTEMPTS = 3
TIMEOUT_LOOP_THRESHOLD = 3

_AUTH_ERR_RE = re.compile(
    r"(?:http\s*(?:error\s*)?401\b|\b401\s+(?:unauthorized|client\s+error)\b|"
    r"ccu-info\s+http\s+40[13]\b|invalid_grant|unauthorized_client|"
    r"token\s+has\s+been\s+expired\s+or\s+revoked|blocked_auth)",
    re.IGNORECASE,
)

_CLI_EXEC_ERR_RE = re.compile(
    r"(?:blocked_cli_error|oserror\s+launching\s+colab\s+cli|"
    r"找不到\s*colab\s*cli|无法启动\s*colab\s*cli|"
    r"colab\s*cli\s*不是有效可执行文件|启动\s*colab\s*cli\s*失败|"
    r"could\s+not\s+locate\s+executable\s+`?colab`?\s+cli)",
    re.IGNORECASE,
)


def sanitize_rolling_config(raw: Optional[dict[str, Any]]) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_ROLLING_CONFIG)
    out["enabled"] = bool(src.get("enabled", out["enabled"]))

    raw_ids = src.get("account_ids")
    clean_ids: list[str] = []
    if isinstance(raw_ids, list):
        seen: set[str] = set()
        for x in raw_ids:
            s = str(x or "").strip()
            if s and s not in seen:
                seen.add(s)
                clean_ids.append(s)
    out["account_ids"] = clean_ids

    def _clamp_int(key: str, lo: int, hi: int, default: int) -> int:
        try:
            val = int(src.get(key, default))
        except (TypeError, ValueError):
            val = default
        return max(lo, min(hi, val))

    def _clamp_float(key: str, lo: float, hi: float, default: float) -> float:
        try:
            val = float(src.get(key, default))
        except (TypeError, ValueError):
            val = default
        return round(max(lo, min(hi, val)), 2)

    out["target_concurrent"] = _clamp_int("target_concurrent", 1, 20, 1)
    out["max_runtime_hours"] = _clamp_float("max_runtime_hours", 0.0, 168.0, 0.0)
    out["default_reclaim_hours"] = _clamp_float("default_reclaim_hours", 1.0, 72.0, 12.0)
    out["preempt_lead_hours"] = _clamp_float("preempt_lead_hours", 0.1, 12.0, 2.0)
    out["easy_window_enabled"] = bool(src.get("easy_window_enabled", True))
    out["easy_window_timezone"] = normalize_easy_window_timezone(
        src.get("easy_window_timezone", DEFAULT_EASY_WINDOW_TIMEZONE)
    )
    raw_win = str(src["easy_windows"] if "easy_windows" in src else out["easy_windows"]).strip()
    if raw_win == "":
        out["easy_windows"] = ""
    else:
        parsed_win = parse_easy_windows(raw_win)
        out["easy_windows"] = format_easy_windows(parsed_win) if parsed_win else DEFAULT_ROLLING_CONFIG["easy_windows"]
    out["easy_window_target_count"] = _clamp_int("easy_window_target_count", 0, 20, 0)
    out["easy_window_min_hours"] = _clamp_float("easy_window_min_hours", 0.0, 48.0, 0.0)
    out["parallel_race_enabled"] = bool(src.get("parallel_race_enabled", True))
    out["auto_keepalive_enabled"] = bool(src.get("auto_keepalive_enabled", True))
    out["auto_reprovision_on_drop"] = bool(src.get("auto_reprovision_on_drop", True))
    out["auto_heal_anomalies"] = bool(src.get("auto_heal_anomalies", True))
    return out


class RollingScheduler:
    """Thread-safe rolling GPU provisioning & drop-recovery coordinator."""

    def __init__(
        self,
        *,
        data_root: Optional[Path] = None,
        action_runner: Callable[[str, str], dict[str, Any]],
    ) -> None:
        self._root = Path(data_root) if data_root else app_paths.data_root()
        self._cfg_path = self._root / "rolling_config.json"
        self._state_path = self._root / "rolling_state.json"
        self._run_action = action_runner
        self._lock = threading.RLock()

        self._config: dict[str, Any] = sanitize_rolling_config(_read_json(self._cfg_path))
        st = _read_json(self._state_path) or {}
        self._cursor: int = int(st.get("cursor") or 0)
        self._instance_starts: dict[str, dict[str, Any]] = (
            dict(st.get("instance_starts")) if isinstance(st.get("instance_starts"), dict) else {}
        )
        self._known_online: dict[str, str] = (
            dict(st.get("known_online")) if isinstance(st.get("known_online"), dict) else {}
        )
        self._retired_until: dict[str, float] = (
            {k: float(v) for k, v in (st.get("retired_until") or {}).items()}
            if isinstance(st.get("retired_until"), dict)
            else {}
        )
        self._window_rotate_pending: dict[str, str] = (
            {str(k): str(v) for k, v in (st.get("window_rotate_pending") or {}).items() if v}
            if isinstance(st.get("window_rotate_pending"), dict)
            else {}
        )
        self._events: list[dict[str, str]] = (
            list(st.get("events") or [])[-25:] if isinstance(st.get("events"), list) else []
        )
        self._intentional_stops: dict[str, float] = {}
        self._action_cooldowns: dict[tuple[str, str], float] = {}
        self._unpooled_since: dict[str, dict[str, Any]] = {}
        self._offline_ka_since: dict[str, float] = {}
        self._heal_attempts: dict[str, dict[str, Any]] = {}
        self._last_tick_at: str = ""

    def _save_config(self) -> None:
        try:
            _write_json(self._cfg_path, self._config)
        except OSError:
            pass

    def _save_state(self) -> None:
        try:
            _write_json(
                self._state_path,
                {
                    "cursor": self._cursor,
                    "instance_starts": self._instance_starts,
                    "known_online": self._known_online,
                    "retired_until": self._retired_until,
                    "window_rotate_pending": self._window_rotate_pending,
                    "events": self._events[-25:],
                },
            )
        except OSError:
            pass

    def _log_event(self, kind: str, message: str, now: Optional[float] = None) -> None:
        entry = {"time": _now_str(now), "kind": kind, "message": message}
        self._events.append(entry)
        self._events = self._events[-25:]

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def update_config(self, updates: dict[str, Any], *, valid_account_ids: Optional[set[str]] = None) -> dict[str, Any]:
        with self._lock:
            prev_cfg = copy.deepcopy(self._config)
            upd = dict(updates or {})
            # If caller changed `easy_window_timezone` without supplying new `easy_windows`,
            # automatically shift existing window times so the effective schedule stays linked!
            if "easy_window_timezone" in upd and "easy_windows" not in upd:
                prev_tz = normalize_easy_window_timezone(prev_cfg.get("easy_window_timezone"))
                new_tz = normalize_easy_window_timezone(upd.get("easy_window_timezone"))
                if new_tz != prev_tz and prev_cfg.get("easy_windows"):
                    upd["easy_windows"] = shift_easy_windows(str(prev_cfg["easy_windows"]), prev_tz, new_tz)
            merged = dict(self._config)
            merged.update(upd)
            cleaned = sanitize_rolling_config(merged)
            if valid_account_ids is not None:
                cleaned["account_ids"] = [aid for aid in cleaned["account_ids"] if aid in valid_account_ids]
            prev_enabled = prev_cfg.get("enabled")
            self._config = cleaned
            watch_keys = (
                "account_ids",
                "target_concurrent",
                "max_runtime_hours",
                "default_reclaim_hours",
                "preempt_lead_hours",
                "easy_window_enabled",
                "easy_window_timezone",
                "easy_windows",
                "easy_window_target_count",
                "easy_window_min_hours",
                "parallel_race_enabled",
            )
            race_note = "，全池并行竞速" if cleaned.get("parallel_race_enabled", True) else "，按序单路补位"
            if cleaned.get("easy_window_enabled") and cleaned.get("easy_windows"):
                cnt_txt = (
                    f"{cleaned['easy_window_target_count']} 台"
                    if int(cleaned.get("easy_window_target_count") or 0) > 0
                    else f"全部 {cleaned['target_concurrent']} 台"
                )
                age_txt = (
                    f"满 {cleaned['easy_window_min_hours']:g}h 换新"
                    if float(cleaned.get("easy_window_min_hours") or 0.0) > 0.0
                    else "强制换新"
                )
                tz_disp = "本机时区" if cleaned["easy_window_timezone"] == "local" else cleaned["easy_window_timezone"]
                win_note = f"，易抢窗口 {cleaned['easy_windows']} [{tz_disp}]（{age_txt} {cnt_txt}）"
            else:
                win_note = ""
            if cleaned["enabled"] != prev_enabled:
                self._log_event(
                    "toggle",
                    f"滚动抢占已{'开启' if cleaned['enabled'] else '关闭'}（目标并发 {cleaned['target_concurrent']} 台，队列 {len(cleaned['account_ids'])} 个账号{(race_note + win_note) if cleaned['enabled'] else ''}）",
                )
            elif any(cleaned.get(k) != prev_cfg.get(k) for k in watch_keys):
                lim_note = (
                    f"上限 {cleaned['max_runtime_hours']:g}h"
                    if cleaned["max_runtime_hours"] > 0
                    else f"回收 {cleaned['default_reclaim_hours']:g}h"
                )
                self._log_event(
                    "config",
                    f"滚动策略已更新：目标并发 {cleaned['target_concurrent']} 台，队列 {len(cleaned['account_ids'])} 个账号，{lim_note}，提前 {cleaned['preempt_lead_hours']:g}h 预热{race_note}{win_note}",
                )
            self._save_config()
            self._save_state()
            return copy.deepcopy(self._config)

    def set_account_selected(self, account_id: str, selected: bool) -> dict[str, Any]:
        aid = str(account_id or "").strip()
        if not aid:
            return self.get_config()
        with self._lock:
            ids = list(self._config.get("account_ids") or [])
            if selected and aid not in ids:
                ids.append(aid)
            elif not selected and aid in ids:
                ids.remove(aid)
            self._config["account_ids"] = ids
            self._save_config()
            return copy.deepcopy(self._config)

    def remove_account(self, account_id: str) -> None:
        with self._lock:
            ids = [x for x in (self._config.get("account_ids") or []) if x != account_id]
            self._config["account_ids"] = ids
            self._instance_starts.pop(account_id, None)
            self._known_online.pop(account_id, None)
            self._retired_until.pop(account_id, None)
            self._window_rotate_pending.pop(account_id, None)
            self._intentional_stops.pop(account_id, None)
            self._unpooled_since.pop(account_id, None)
            self._offline_ka_since.pop(account_id, None)
            self._heal_attempts.pop(account_id, None)
            self._save_config()
            self._save_state()

    def mark_intentional_stop(self, account_id: str, now: Optional[float] = None) -> None:
        ts = now if now is not None else time.time()
        with self._lock:
            self._intentional_stops[account_id] = ts + 300.0
            self._known_online.pop(account_id, None)
            self._instance_starts.pop(account_id, None)
            self._window_rotate_pending.pop(account_id, None)
            self._unpooled_since.pop(account_id, None)
            self._offline_ka_since.pop(account_id, None)
            self._heal_attempts.pop(account_id, None)
            self._save_state()

    def _effective_limits(self, cfg: dict[str, Any]) -> tuple[float, float]:
        max_h = float(cfg.get("max_runtime_hours") or 0.0)
        def_h = float(cfg.get("default_reclaim_hours") or 12.0)
        lead_h = float(cfg.get("preempt_lead_hours") or 2.0)
        eff_limit = max_h if max_h > 0.0 else def_h
        eff_lead = min(lead_h, eff_limit * 0.5) if eff_limit > 0.0 else 0.0
        return eff_limit, eff_lead

    def _can_fire(self, aid: str, action: str, now: float, cooldown_s: float = 90.0) -> bool:
        key = (aid, action)
        last = self._action_cooldowns.get(key, 0.0)
        if (now - last) < cooldown_s:
            return False
        self._action_cooldowns[key] = now
        return True

    def _seed_birth_time(
        self,
        acct: dict[str, Any],
        ep: str,
        gw_started_by_email: dict[str, float],
        now: float,
    ) -> float:
        aid = acct["id"]
        rec = self._instance_starts.get(aid)
        if isinstance(rec, dict) and rec.get("endpoint") == ep and float(rec.get("started_at") or 0.0) > 0:
            birth = float(rec["started_at"])
        else:
            birth = 0.0

        # Prefer accurate gateway started_at when available (especially after app restart or migration)
        email_low = str(acct.get("email") or "").strip().lower()
        gw_st = gw_started_by_email.get(email_low, 0.0)
        if gw_st > 0 and (birth <= 0 or gw_st < birth):
            # Sanity bound: within last 48h
            if 0 <= (now - gw_st) <= 48 * 3600:
                birth = gw_st

        if birth <= 0:
            birth = now

        self._instance_starts[aid] = {"endpoint": ep, "started_at": round(birth, 1)}
        return birth

    @staticmethod
    def _extract_deploy_phase(acct: dict[str, Any]) -> str:
        dep = acct.get("deploy") if isinstance(acct.get("deploy"), dict) else {}
        prov = acct.get("provision") if isinstance(acct.get("provision"), dict) else {}
        return str(dep.get("phase") or prov.get("phase") or "").strip().lower()

    def _get_heal_count(self, aid: str, ep: str) -> int:
        rec = self._heal_attempts.get(aid)
        if isinstance(rec, dict) and rec.get("endpoint") == ep:
            return int(rec.get("count") or 0)
        return 0

    def _bump_heal_count(self, aid: str, ep: str, ts: float) -> int:
        cnt = self._get_heal_count(aid, ep) + 1
        self._heal_attempts[aid] = {"endpoint": ep, "count": cnt, "last_at": ts}
        return cnt

    @staticmethod
    def _is_auth_unauthorized(acct: dict[str, Any]) -> bool:
        acct_info = acct.get("account") if isinstance(acct.get("account"), dict) else {}
        pv_info = acct.get("provision") if isinstance(acct.get("provision"), dict) else {}
        auth_st = str(acct_info.get("auth_status") or "").strip().lower()
        if auth_st == "unauthorized":
            return True
        if acct_info.get("http_status") in (401, 403):
            return True
        if pv_info.get("state") == "blocked_auth" or pv_info.get("phase") == "blocked_auth":
            return True
        if auth_st in ("ok", "network_error") or acct_info.get("http_status") == 200:
            return False
        for txt in (acct_info.get("error"), acct.get("error"), pv_info.get("last_error")):
            if txt and _AUTH_ERR_RE.search(str(txt)):
                return True
        return False

    @staticmethod
    def _is_cli_blocked(acct: dict[str, Any]) -> bool:
        """Return True when the local `colab` CLI executable cannot be launched
        (e.g. missing, pointed at a folder, or blocked by antivirus WinError 5/225)."""
        pv_info = acct.get("provision") if isinstance(acct.get("provision"), dict) else {}
        if pv_info.get("state") == "blocked_cli_error" or pv_info.get("phase") == "blocked_cli_error":
            return True
        for txt in (acct.get("error"), pv_info.get("last_error")):
            if txt and _CLI_EXEC_ERR_RE.search(str(txt)):
                return True
        return False

    @staticmethod
    def _is_session_limit_blocked(acct: dict[str, Any]) -> bool:
        """Return True when provisioning stopped due to HTTP 412 (another active session occupies quota)."""
        pv_info = acct.get("provision") if isinstance(acct.get("provision"), dict) else {}
        return pv_info.get("state") == "blocked_session_limit" or pv_info.get("phase") == "blocked_session_limit"

    @staticmethod
    def _is_actively_deploying(acct: dict[str, Any]) -> bool:
        """Trust live-PID-verified `deploy.deploying` boolean when present so a stale
        `phase='deploying'` left on disk after a killed/crashed upgrade never blocks auto-heal."""
        dep = acct.get("deploy")
        if isinstance(dep, dict) and "deploying" in dep:
            return bool(dep.get("deploying"))
        return RollingScheduler._extract_deploy_phase(acct) == "deploying"

    @staticmethod
    def _has_transient_poll_error(acct: dict[str, Any]) -> bool:
        """Return True when session listing failed transiently or hasn't finished initial sync,
        so an empty `sessions=[]` is NOT falsely treated as an instance drop."""
        if acct.get("synced") is False:
            return True
        return bool(str(acct.get("error") or "").strip())

    @staticmethod
    def _is_serving_ready(
        acct: dict[str, Any],
        *,
        gateway_enabled: Optional[bool],
        gateway_reachable: bool,
    ) -> bool:
        """Return True ONLY when an online VM has finished provisioning & deployment and is
        verified healthy to serve traffic — preventing premature retirement of old instances
        during the allocation -> deploy handoff or model startup window."""
        if RollingScheduler._is_actively_deploying(acct):
            return False
        pv_info = acct.get("provision") if isinstance(acct.get("provision"), dict) else {}
        if bool(pv_info.get("provisioning")):
            return False
        dep_info = acct.get("deploy") if isinstance(acct.get("deploy"), dict) else {}
        dep_phase = RollingScheduler._extract_deploy_phase(acct)
        if dep_phase in ("deploy_failed", "deploy_interrupted", "provisioning", "allocated", "deploying"):
            return False
        if gateway_enabled is True:
            if gateway_reachable:
                return bool(acct.get("gateway_healthy"))
            if "deployed" in dep_info:
                return bool(dep_info.get("deployed")) or dep_phase == "done"
            return True
        if "deployed" in dep_info:
            return bool(dep_info.get("deployed")) or dep_phase == "done"
        return True

    def _evaluate_account_anomaly(
        self,
        acct: dict[str, Any],
        *,
        ts: float,
        gateway_enabled: Optional[bool],
        gateway_reachable: bool,
        assume_provisioning: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Read-only anomaly classification for a single account (shared by get_snapshot & tick)."""
        aid = acct["id"]
        email = str(acct.get("email") or aid)
        sess = acct.get("sessions") or []
        has_sess = len(sess) > 0
        ep = str(sess[0].get("endpoint") or sess[0].get("name") or "active") if has_sess else ""
        acct_info = acct.get("account") if isinstance(acct.get("account"), dict) else {}
        pv_info = acct.get("provision") or {}
        dep_info = acct.get("deploy") or {}
        ka_info = acct.get("keepalive") or {}
        is_prov = bool(pv_info.get("provisioning")) or bool(assume_provisioning)
        is_dep = self._is_actively_deploying(acct)
        dep_phase = self._extract_deploy_phase(acct)
        dep_err = str(dep_info.get("error") or "").strip()

        # 0. Colab HTTP 401 / OAuth authorization revoked or missing required colaboratory scope
        if self._is_auth_unauthorized(acct):
            missing = acct_info.get("missing_scopes") if isinstance(acct_info.get("missing_scopes"), list) else []
            if "colaboratory" in missing:
                msg = (
                    "Google 授权令牌缺少 colaboratory 权限（Colab 返回 401），无法抢占或查询余额；"
                    "请点击「🔑 重授权」并在 Google 授权页勾选全部权限复选框"
                )
            else:
                msg = (
                    "Colab 接口返回 401 未授权（授权过期/被撤销或账号受限），"
                    "已阻止无效抢占空转；请点击「🔑 重授权」重新绑定或检查 Colab 网页端"
                )
            return {
                "account_id": aid,
                "email": email,
                "code": "auth_unauthorized",
                "severity": "critical",
                "title": "鉴权失效 (401)",
                "message": msg,
                "since_s": 0,
                "attempts": 0,
                "max_attempts": 0,
                "exhausted": True,
                "burning_cu": False,
                "endpoint": ep,
            }

        # 0b. Local `colab` CLI cannot be executed (missing / directory / AV WinError 5/225)
        if self._is_cli_blocked(acct) and not has_sess:
            err_raw = str(acct.get("error") or pv_info.get("last_error") or "").strip()
            err_hint = f"（{err_raw[:120]}）" if err_raw else ""
            return {
                "account_id": aid,
                "email": email,
                "code": "cli_exec_error",
                "severity": "critical",
                "title": "Colab CLI 无法启动",
                "message": (
                    f"本地 colab CLI 启动失败{err_hint}，已暂停自动轮询避免空转刷日志；"
                    "请在「参数与调优配置」中将「Colab CLI 路径」留空或指向具体的 colab.exe，并检查杀毒软件拦截"
                ),
                "since_s": 0,
                "attempts": 0,
                "max_attempts": 0,
                "exhausted": True,
                "burning_cu": False,
                "endpoint": ep,
            }

        # 0c. Provisioning blocked by HTTP 412 (another active session occupies account quota)
        if self._is_session_limit_blocked(acct):
            err_raw = str(pv_info.get("last_error") or "").strip()
            err_hint = f"（{err_raw[:120]}）" if err_raw else ""
            return {
                "account_id": aid,
                "email": email,
                "code": "session_limit_412",
                "severity": "error",
                "title": "会话数超限 (412)",
                "message": (
                    f"该账号已有其他活跃实例占坑导致无法分配目标 GPU{err_hint}；"
                    "请先点击「⏏ 释放」关闭占位实例后再启动抢占"
                ),
                "since_s": 0,
                "attempts": 0,
                "max_attempts": 0,
                "exhausted": True,
                "burning_cu": bool(has_sess),
                "endpoint": ep,
            }

        # 1. Online GPU stuck in deploy_failed -> burning CU with no model serving
        if has_sess and not is_dep and not is_prov and dep_phase == "deploy_failed":
            attempts = self._get_heal_count(aid, ep)
            exhausted = attempts >= MAX_HEAL_ATTEMPTS
            err_hint = f"（{dep_err[:90]}）" if dep_err else ""
            if exhausted:
                msg = f"连续 {MAX_HEAL_ATTEMPTS} 次自动重部署仍失败{err_hint}，实例正在空烧积分，建议查看日志或点击「释放」止损"
            else:
                retry_txt = f"已自愈重试 {attempts}/{MAX_HEAL_ATTEMPTS} 次" if attempts else "将自动重试部署入池"
                msg = f"GPU 实例在线但部署失败{err_hint} · {retry_txt}"
            return {
                "account_id": aid,
                "email": email,
                "code": "deploy_failed_online",
                "severity": "critical" if exhausted else "error",
                "title": "多次重部署失败 · 建议释放" if exhausted else "部署失败 · 空机烧分",
                "message": msg,
                "since_s": 0,
                "attempts": attempts,
                "max_attempts": MAX_HEAL_ATTEMPTS,
                "exhausted": exhausted,
                "burning_cu": True,
                "endpoint": ep,
            }

        # 2. Online GPU not registered / unhealthy in gateway (only when gateway probe itself is healthy)
        if (
            gateway_enabled is True
            and gateway_reachable
            and has_sess
            and not is_dep
            and not is_prov
            and not bool(acct.get("gateway_healthy"))
        ):
            rec = self._unpooled_since.get(aid)
            unpooled_s = max(0, int(ts - float(rec["since"]))) if (isinstance(rec, dict) and rec.get("endpoint") == ep) else 0
            attempts = self._get_heal_count(aid, ep)
            interrupted = dep_phase == "deploy_interrupted"
            if unpooled_s >= UNPOOLED_DEBOUNCE_S or attempts > 0 or interrupted:
                exhausted = attempts >= MAX_HEAL_ATTEMPTS
                mins = max(1, unpooled_s // 60)
                if exhausted:
                    msg = f"在线实例持续未入池且连续 {MAX_HEAL_ATTEMPTS} 次自动重部署失败，已停止空机保活，建议检查日志或释放实例"
                elif interrupted and unpooled_s < UNPOOLED_DEBOUNCE_S:
                    retry_txt = f"已重试 {attempts}/{MAX_HEAL_ATTEMPTS} 次" if attempts else "将立即自动补部署入池"
                    msg = f"实例在线但上次部署被中断（如升级或重启）· {retry_txt}"
                else:
                    retry_txt = f"已重试 {attempts}/{MAX_HEAL_ATTEMPTS} 次" if attempts else "将自动重部署并重连隧道"
                    msg = f"实例在线已持续 {mins} 分钟未接入网关（可能部署中断或隧道掉线）· {retry_txt}"
                return {
                    "account_id": aid,
                    "email": email,
                    "code": "online_not_in_pool",
                    "severity": "critical" if exhausted else "error",
                    "title": (
                        "多次入池失败 · 建议释放"
                        if exhausted
                        else ("部署中断 · 自动补部署" if (interrupted and unpooled_s < UNPOOLED_DEBOUNCE_S) else f"在线未入池 ({mins}m)")
                    ),
                    "message": msg,
                    "since_s": unpooled_s,
                    "attempts": attempts,
                    "max_attempts": MAX_HEAL_ATTEMPTS,
                    "exhausted": exhausted,
                    "burning_cu": True,
                    "endpoint": ep,
                }

        # 3. No active session yet keepalive loop is still running idle
        if not has_sess and not is_dep and bool(ka_info.get("running")) and not self._has_transient_poll_error(acct):
            off_since = self._offline_ka_since.get(aid)
            off_s = max(0, int(ts - off_since)) if off_since else 0
            if is_prov or off_s >= OFFLINE_KA_DEBOUNCE_S:
                return {
                    "account_id": aid,
                    "email": email,
                    "code": "idle_keepalive_offline",
                    "severity": "warn",
                    "title": "无实例空转保活",
                    "message": "当前无在线 GPU 实例但保活进程仍在空转，将自动清理",
                    "since_s": off_s,
                    "attempts": 0,
                    "max_attempts": 1,
                    "exhausted": False,
                    "burning_cu": False,
                    "endpoint": "",
                }

        # 4. Provisioner stuck in consecutive timeout loop (abnormal compared to fast ~35s 503 polling)
        if is_prov and not has_sess and not is_dep:
            try:
                consec_to = int(pv_info.get("consecutive_timeouts") or 0)
            except (TypeError, ValueError):
                consec_to = 0
            if consec_to >= TIMEOUT_LOOP_THRESHOLD:
                return {
                    "account_id": aid,
                    "email": email,
                    "code": "provision_timeout_loop",
                    "severity": "warn",
                    "title": f"抢占持续超时 ({consec_to}次)",
                    "message": (
                        f"已连续 {consec_to} 轮抢占均超时（正常无卡应约 35s 返回 503），"
                        "请检查代理连通性、账号鉴权状态或点击「日志」排查"
                    ),
                    "since_s": 0,
                    "attempts": consec_to,
                    "max_attempts": TIMEOUT_LOOP_THRESHOLD,
                    "exhausted": False,
                    "burning_cu": False,
                    "endpoint": "",
                }

        return None

    def get_snapshot(
        self,
        accounts_list: list[dict[str, Any]],
        *,
        now: Optional[float] = None,
        gateway_enabled: Optional[bool] = None,
        gateway_reachable: bool = True,
    ) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        with self._lock:
            cfg = copy.deepcopy(self._config)
            eff_limit_h, eff_lead_h = self._effective_limits(cfg)
            easy_tz = cfg.get("easy_window_timezone", DEFAULT_EASY_WINDOW_TIMEZONE)
            win_info = (
                match_easy_window_info(ts, cfg.get("easy_windows", ""), easy_tz)
                if cfg.get("easy_window_enabled") and cfg.get("easy_windows")
                else None
            )
            active_easy_window = win_info[0] if win_info else ""
            active_win_start_ts = win_info[1] if win_info else 0.0
            easy_min_h = float(cfg.get("easy_window_min_hours") or 0.0)
            valid_ids = {a["id"] for a in accounts_list}
            pool_ids = [aid for aid in cfg["account_ids"] if aid in valid_ids]
            pool_pos = {aid: idx + 1 for idx, aid in enumerate(pool_ids)}

            per_account: dict[str, dict[str, Any]] = {}
            anomalies: list[dict[str, Any]] = []
            online_in_pool = 0
            preempt_due_in_pool = 0
            in_flight_in_pool = 0
            any_online = False
            for a in accounts_list:
                aid = a["id"]
                in_pool = aid in pool_pos
                sess = a.get("sessions") or []
                is_online = len(sess) > 0
                if is_online:
                    any_online = True
                is_in_flight = bool((a.get("provision") or {}).get("provisioning") or (a.get("deploy") or {}).get("deploying"))
                rec = self._instance_starts.get(aid) or {}
                started_at = float(rec.get("started_at") or 0.0) if is_online else 0.0
                runtime_s = max(0, int(ts - started_at)) if (is_online and started_at > 0) else 0
                runtime_h = runtime_s / 3600.0 if runtime_s > 0 else 0.0
                preempt_at_s = max(0, int((eff_limit_h - eff_lead_h) * 3600))
                limit_s = int(eff_limit_h * 3600)
                window_rotate_due = bool(
                    is_online
                    and started_at > 0
                    and active_easy_window
                    and started_at < active_win_start_ts
                    and (easy_min_h <= 0.0 or runtime_h >= easy_min_h)
                )
                preempt_due = bool(is_online and started_at > 0 and (runtime_s >= preempt_at_s or window_rotate_due))
                hard_expired = bool(is_online and started_at > 0 and cfg["max_runtime_hours"] > 0 and runtime_h >= cfg["max_runtime_hours"])
                if in_pool:
                    if is_online:
                        online_in_pool += 1
                    if preempt_due:
                        preempt_due_in_pool += 1
                    if is_in_flight:
                        in_flight_in_pool += 1
                anom = self._evaluate_account_anomaly(
                    a,
                    ts=ts,
                    gateway_enabled=gateway_enabled,
                    gateway_reachable=gateway_reachable,
                )
                if anom:
                    anomalies.append(anom)
                per_account[aid] = {
                    "in_rolling": in_pool,
                    "order": pool_pos.get(aid, 0),
                    "started_at": started_at,
                    "runtime_s": runtime_s,
                    "effective_limit_h": eff_limit_h,
                    "preempt_in_s": max(0, preempt_at_s - runtime_s) if (is_online and started_at > 0) else None,
                    "limit_in_s": max(0, limit_s - runtime_s) if (is_online and started_at > 0) else None,
                    "preempt_due": preempt_due,
                    "window_rotate_due": window_rotate_due,
                    "hard_expired": hard_expired,
                    "anomaly": anom,
                }

            if gateway_enabled is True and not gateway_reachable and any_online:
                anomalies.append(
                    {
                        "account_id": "",
                        "email": "",
                        "code": "gateway_unreachable",
                        "severity": "warn",
                        "title": "网关探活离线",
                        "message": "当前无法访问网关状态接口，已暂停「在线未入池」自动重部署以防误判",
                        "since_s": 0,
                        "attempts": 0,
                        "max_attempts": 0,
                        "exhausted": False,
                        "burning_cu": False,
                        "endpoint": "",
                    }
                )

            return {
                "config": cfg,
                "pool_count": len(pool_ids),
                "online_in_pool": online_in_pool,
                "preempt_due_in_pool": preempt_due_in_pool,
                "in_flight_in_pool": in_flight_in_pool,
                "effective_limit_h": eff_limit_h,
                "effective_lead_h": eff_lead_h,
                "active_easy_window": active_easy_window,
                "cursor": self._cursor,
                "last_tick_at": self._last_tick_at,
                "events": list(self._events[-15:]),
                "anomalies": anomalies,
                "anomaly_count": len(anomalies),
                "per_account": per_account,
            }

    def tick(
        self,
        accounts_list: list[dict[str, Any]],
        gateway_nodes: Optional[list[dict[str, Any]]] = None,
        *,
        now: Optional[float] = None,
        gateway_enabled: Optional[bool] = None,
        gateway_reachable: bool = True,
    ) -> list[dict[str, Any]]:
        """Run one non-blocking scheduling pass. Returns list of executed actions."""
        ts = now if now is not None else time.time()
        actions_to_run: list[tuple[str, str, str]] = []  # (account_id, action, reason)

        gw_started_by_email: dict[str, float] = {}
        for gn in gateway_nodes or []:
            if not isinstance(gn, dict):
                continue
            rt = gn.get("runtime") if isinstance(gn.get("runtime"), dict) else {}
            em = str(rt.get("account") or "").strip().lower()
            st_ts = float(gn.get("started_at") or 0.0)
            if em and st_ts > 0:
                gw_started_by_email[em] = st_ts

        with self._lock:
            self._last_tick_at = _now_str(ts)
            cfg = copy.deepcopy(self._config)
            acct_map = {a["id"]: a for a in accounts_list}
            state_dirty = False

            # Purge expired intentional stop markers & retirement cooldowns
            self._intentional_stops = {k: v for k, v in self._intentional_stops.items() if v > ts}
            self._retired_until = {k: v for k, v in self._retired_until.items() if v > ts}

            # 1. Sync online tracking & detect unexpected drops
            dropped_ids: list[str] = []
            assumed_online_ids: set[str] = set()
            for a in accounts_list:
                aid = a["id"]
                sess = a.get("sessions") or []
                is_in_flight = bool((a.get("provision") or {}).get("provisioning") or self._is_actively_deploying(a))
                if sess:
                    ep = str(sess[0].get("endpoint") or sess[0].get("name") or "active")
                    self._seed_birth_time(a, ep, gw_started_by_email, ts)
                    if self._known_online.get(aid) != ep:
                        self._known_online[aid] = ep
                        state_dirty = True
                    if self._window_rotate_pending.get(aid) not in (None, ep):
                        self._window_rotate_pending.pop(aid, None)
                        state_dirty = True
                    self._intentional_stops.pop(aid, None)
                else:
                    if aid in self._known_online:
                        if self._has_transient_poll_error(a):
                            # Preserve known online state & birth time across transient list_sessions/proxy glitches
                            assumed_online_ids.add(aid)
                            continue
                        self._known_online.pop(aid, None)
                        self._instance_starts.pop(aid, None)
                        if aid in self._window_rotate_pending:
                            self._window_rotate_pending.pop(aid, None)
                        state_dirty = True
                        if aid not in self._intentional_stops and not is_in_flight:
                            dropped_ids.append(aid)

            # 1.5 Track per-account anomaly timers & clear heal counters upon recovery
            for a in accounts_list:
                aid = a["id"]
                sess = a.get("sessions") or []
                has_sess = len(sess) > 0
                ep = str(sess[0].get("endpoint") or sess[0].get("name") or "active") if has_sess else ""
                dep_info = a.get("deploy") or {}
                pv_info = a.get("provision") or {}
                ka_info = a.get("keepalive") or {}
                dep_phase = self._extract_deploy_phase(a)
                is_dep = self._is_actively_deploying(a)
                is_prov = bool(pv_info.get("provisioning"))

                if has_sess and not is_dep and not is_prov:
                    self._offline_ka_since.pop(aid, None)
                    if gateway_enabled is True and gateway_reachable:
                        if bool(a.get("gateway_healthy")):
                            self._unpooled_since.pop(aid, None)
                            self._heal_attempts.pop(aid, None)
                        else:
                            rec = self._unpooled_since.get(aid)
                            if not isinstance(rec, dict) or rec.get("endpoint") != ep:
                                self._unpooled_since[aid] = {"endpoint": ep, "since": ts}
                    else:
                        if dep_phase == "done":
                            self._heal_attempts.pop(aid, None)
                else:
                    if not has_sess and self._has_transient_poll_error(a):
                        # Preserve anomaly timers across transient list_sessions/proxy errors
                        continue
                    self._unpooled_since.pop(aid, None)
                    if not has_sess:
                        self._heal_attempts.pop(aid, None)
                        if ka_info.get("running") and not is_dep:
                            self._offline_ka_since.setdefault(aid, ts)
                        else:
                            self._offline_ka_since.pop(aid, None)
                    else:
                        self._offline_ka_since.pop(aid, None)

            # 2. Auto-Keepalive Master Switch (never keep a deploy_failed or undeployed empty VM burning CU!)
            if cfg["auto_keepalive_enabled"]:
                for a in accounts_list:
                    aid = a["id"]
                    if not a.get("enabled", True):
                        continue
                    sess = a.get("sessions") or []
                    dep_info = a.get("deploy") or {}
                    dep_phase = self._extract_deploy_phase(a)
                    is_dep = self._is_actively_deploying(a)
                    ka_info = a.get("keepalive") or {}
                    if not sess or is_dep or ka_info.get("running") or ka_info.get("manual_stopped"):
                        continue
                    if dep_phase in ("deploy_failed", "deploy_interrupted"):
                        continue
                    if gateway_enabled is True and gateway_reachable and not bool(a.get("gateway_healthy")) and not bool(dep_info.get("deployed")):
                        continue
                    if self._can_fire(aid, "keepalive_start", ts, cooldown_s=90.0):
                        actions_to_run.append((aid, "keepalive_start", f"自动保活: 为在线账号 {a.get('email') or aid} 拉起保活守护"))

            # 3. Rolling Provisioning Pool
            pool_ids = [
                aid
                for aid in cfg["account_ids"]
                if aid in acct_map and acct_map[aid].get("enabled", True)
            ]
            pool_set = set(pool_ids)

            if cfg["enabled"] and pool_ids:
                target = int(cfg["target_concurrent"])
                max_h = float(cfg["max_runtime_hours"])
                eff_limit_h, eff_lead_h = self._effective_limits(cfg)
                preempt_threshold_s = max(0.0, (eff_limit_h - eff_lead_h) * 3600.0)
                easy_tz = cfg.get("easy_window_timezone", DEFAULT_EASY_WINDOW_TIMEZONE)
                win_info = (
                    match_easy_window_info(ts, cfg.get("easy_windows", ""), easy_tz)
                    if cfg.get("easy_window_enabled") and cfg.get("easy_windows")
                    else None
                )
                active_easy_window = win_info[0] if win_info else ""
                active_win_start_ts = win_info[1] if win_info else 0.0
                easy_tz_tag = "" if easy_tz == "local" else f" {easy_tz}"
                easy_win_disp = f"{active_easy_window}{easy_tz_tag}" if active_easy_window else ""
                easy_min_h = float(cfg.get("easy_window_min_hours") or 0.0)
                easy_win_count = int(cfg.get("easy_window_target_count") or 0)
                win_fresh_goal = target if easy_win_count <= 0 else min(target, easy_win_count)

                online_pool: list[str] = []
                ready_online_pool: list[str] = []
                non_expiring_online: list[str] = []
                preempt_due_list: list[tuple[float, str, str]] = []   # (age_s, aid, "window"|"normal")
                retire_candidates: list[tuple[float, str, str]] = []  # (age_s, aid, "hard"|"window"|"window_pending")
                in_flight_pool: list[str] = []
                deploying_pool: list[str] = []
                provisioning_only_pool: list[str] = []
                idle_pool: list[str] = []

                online_records: list[dict[str, Any]] = []
                window_old_candidates: list[tuple[float, str]] = []
                fresh_ready_in_window = 0

                # Pass 1: classify each pool member cleanly (bootstrapping vs serving-ready vs polling vs idle)
                for aid in pool_ids:
                    a = acct_map[aid]
                    sess = a.get("sessions") or []
                    is_assumed_online = (not sess) and (aid in assumed_online_ids)
                    has_online = bool(sess) or is_assumed_online
                    ep = (
                        str(sess[0].get("endpoint") or sess[0].get("name") or "active")
                        if sess
                        else str(self._known_online.get(aid) or "")
                    )
                    is_dep_a = self._is_actively_deploying(a)
                    dep_phase_a = self._extract_deploy_phase(a)
                    is_prov_a = bool((a.get("provision") or {}).get("provisioning"))
                    is_in_flight = bool(is_prov_a or is_dep_a)
                    is_ready_serving = bool(
                        sess
                        and not is_assumed_online
                        and self._is_serving_ready(
                            a,
                            gateway_enabled=gateway_enabled,
                            gateway_reachable=gateway_reachable,
                        )
                    )
                    is_bootstrapping = bool(
                        sess
                        and not is_assumed_online
                        and not is_ready_serving
                        and (
                            is_dep_a
                            or (is_prov_a and dep_phase_a not in ("deploy_failed", "deploy_interrupted"))
                            or dep_phase_a in ("provisioning", "allocated", "deploying")
                        )
                    )

                    if is_bootstrapping:
                        # Freshly allocated VM in allocation->deploy handoff or actively compiling/deploying:
                        # counts as in-flight & secured capacity, NEVER yet ready to retire an old healthy node!
                        online_pool.append(aid)
                        deploying_pool.append(aid)
                        in_flight_pool.append(aid)
                    elif has_online:
                        online_pool.append(aid)
                        if is_ready_serving:
                            ready_online_pool.append(aid)
                        started = float((self._instance_starts.get(aid) or {}).get("started_at") or ts)
                        age_s = max(0.0, ts - started)
                        age_h = age_s / 3600.0
                        if active_easy_window:
                            if started >= active_win_start_ts:
                                if is_ready_serving:
                                    fresh_ready_in_window += 1
                            elif easy_min_h <= 0.0 or age_h >= easy_min_h:
                                window_old_candidates.append((age_s, aid))
                        online_records.append(
                            {
                                "aid": aid,
                                "ep": ep,
                                "is_assumed_online": is_assumed_online,
                                "is_ready_serving": is_ready_serving,
                                "is_prov_a": is_prov_a,
                                "is_dep_a": is_dep_a,
                                "age_s": age_s,
                                "age_h": age_h,
                            }
                        )
                    elif is_in_flight:
                        if is_dep_a:
                            deploying_pool.append(aid)
                            in_flight_pool.append(aid)
                        elif (
                            not self._is_auth_unauthorized(a)
                            and not self._is_cli_blocked(a)
                            and not self._is_session_limit_blocked(a)
                        ):
                            in_flight_pool.append(aid)
                            provisioning_only_pool.append(aid)
                    elif (
                        not self._is_auth_unauthorized(a)
                        and not self._is_cli_blocked(a)
                        and not self._is_session_limit_blocked(a)
                    ):
                        idle_pool.append(aid)

                # Determine which old online instances must rotate in the active easy window
                window_due_ids: set[str] = set()
                if active_easy_window and window_old_candidates and win_fresh_goal > 0:
                    window_old_candidates.sort(key=lambda x: x[0], reverse=True)
                    excess_ready = max(0, len(ready_online_pool) - target)
                    need_more_fresh = max(0, win_fresh_goal - fresh_ready_in_window)
                    due_old_count = min(len(window_old_candidates), excess_ready + need_more_fresh)
                    window_due_ids = {aid for _, aid in window_old_candidates[:due_old_count]}

                # Pass 2: finalize expiry / pre-warm / retirement sets for online instances
                for rec in online_records:
                    aid = rec["aid"]
                    ep = rec["ep"]
                    age_s = rec["age_s"]
                    age_h = rec["age_h"]
                    is_assumed_online = rec["is_assumed_online"]
                    is_ready_serving = rec["is_ready_serving"]
                    is_normal_preempt = age_s >= preempt_threshold_s
                    is_hard_expired = max_h > 0.0 and age_h >= max_h
                    is_window_due = aid in window_due_ids
                    is_pending_win_retire = bool(ep and self._window_rotate_pending.get(aid) == ep)
                    if is_window_due and ep and self._window_rotate_pending.get(aid) != ep:
                        self._window_rotate_pending[aid] = ep
                        state_dirty = True
                    if is_normal_preempt or is_window_due:
                        due_kind = "window" if (is_window_due and not is_normal_preempt) else "normal"
                        preempt_due_list.append((age_s, aid, due_kind))
                    elif is_ready_serving or is_assumed_online:
                        non_expiring_online.append(aid)
                    if not is_assumed_online and (is_hard_expired or is_window_due or is_pending_win_retire):
                        retire_kind = (
                            "hard"
                            if is_hard_expired
                            else ("window" if is_window_due else "window_pending")
                        )
                        retire_candidates.append((age_s, aid, retire_kind))
                    if rec["is_prov_a"] and not rec["is_dep_a"]:
                        provisioning_only_pool.append(aid)

                # Clear stale window-rotation markers once the easy window has ended with no pending handover
                if (
                    not active_easy_window
                    and not deploying_pool
                    and len(ready_online_pool) <= target
                    and self._window_rotate_pending
                ):
                    self._window_rotate_pending.clear()
                    state_dirty = True

                # 3a. Retire expired / easy-window-due accounts ONLY while maintaining >= target_concurrent ready online!
                # (Or rotate immediately if pool_size <= target and no standby accounts exist.)
                retire_candidates.sort(key=lambda x: x[0], reverse=True)  # oldest first
                remaining_ready = len(ready_online_pool)
                for age_s, aid, retire_kind in retire_candidates:
                    can_retire_safely = (remaining_ready - 1) >= target
                    solo_self_rotate = (
                        retire_kind in ("hard", "window")
                        and (len(pool_ids) <= target)
                        and (len(idle_pool) == 0)
                        and (len(in_flight_pool) == 0)
                        and not self._is_cli_blocked(acct_map[aid])
                    )
                    if can_retire_safely or solo_self_rotate:
                        if self._can_fire(aid, "stop_instance", ts, cooldown_s=120.0):
                            em = acct_map[aid].get("email") or aid
                            self._retired_until[aid] = ts + 180.0
                            self._intentional_stops[aid] = ts + 300.0
                            self._known_online.pop(aid, None)
                            self._instance_starts.pop(aid, None)
                            self._window_rotate_pending.pop(aid, None)
                            if aid in non_expiring_online:
                                non_expiring_online.remove(aid)
                            state_dirty = True
                            remaining_ready -= 1
                            if retire_kind == "hard":
                                reason = (
                                    f"时长到期回收: {em} 已运行 {age_s / 3600.0:.1f}h (上限 {max_h:g}h)，"
                                    + ("替代实例已就绪，自动回收释放" if can_retire_safely else "无其他备选账号，自动释放后重抢")
                                )
                            else:
                                win_tag = f" ({easy_win_disp})" if easy_win_disp else ""
                                age_tag = f" (满 {easy_min_h:g}h)" if easy_min_h > 0.0 else ""
                                reason = (
                                    f"易抢窗口轮换回收{win_tag}: {em} 已运行 {age_s / 3600.0:.1f}h{age_tag}，"
                                    + ("新实例已部署就绪，自动释放旧实例并重新计时" if can_retire_safely else "无其他备选账号，易抢时段直接释放重抢并重新计时")
                                )
                            actions_to_run.append((aid, "stop_instance", reason))
                            if solo_self_rotate:
                                reprov_msg = (
                                    f"易抢窗口重抢 ({easy_win_disp}): {em} 已释放旧实例，立即重新抢占并重新计时"
                                    if retire_kind == "window"
                                    else f"时长到期轮换: 重新启动 {em} 抢占"
                                )
                                actions_to_run.append((aid, "provision_start", reprov_msg))

                # 3b. Pre-warm before expiry / easy-window early rotation AND maintain target_concurrent online
                # Respect `auto_reprovision_on_drop`: if disabled, only start for proactive pre-warm,
                # not to refill accounts that dropped unexpectedly.
                pool_drops = [d for d in dropped_ids if d in pool_set]
                allow_fill = cfg["auto_reprovision_on_drop"] or (len(preempt_due_list) > 0) or (len(pool_drops) == 0)
                secured_cnt = len(non_expiring_online) + len(deploying_pool)
                if allow_fill and idle_pool:
                    preempt_due_list.sort(key=lambda x: x[0], reverse=True)
                    parallel_mode = bool(cfg.get("parallel_race_enabled", True))
                    n_pool = len(pool_ids)
                    start_idx = self._cursor % n_pool if n_pool else 0
                    ordered_pool = pool_ids[start_idx:] + pool_ids[:start_idx]
                    # Prefer standby accounts that weren't just retired
                    fresh_idle = [x for x in ordered_pool if x in idle_pool and x not in self._retired_until]
                    cooled_idle = [x for x in ordered_pool if x in idle_pool and x in self._retired_until]

                    if parallel_mode:
                        # Full-pool parallel racing: whenever secured capacity < target, launch ALL
                        # eligible idle accounts in the rolling pool simultaneously; step 3c stops
                        # surplus pollers the instant secured capacity reaches target.
                        unfilled = max(0, target - secured_cnt)
                        candidates = fresh_idle if (fresh_idle or in_flight_pool) else cooled_idle
                        pick_limit = len(candidates) if unfilled > 0 else 0
                    else:
                        candidates = fresh_idle + cooled_idle
                        pick_limit = max(0, target - (len(non_expiring_online) + len(in_flight_pool)))

                    picked_cnt = 0
                    for cand in candidates:
                        if picked_cnt >= pick_limit:
                            break
                        if not self._can_fire(cand, "provision_start", ts, cooldown_s=60.0):
                            continue
                        em = acct_map[cand].get("email") or cand
                        if preempt_due_list:
                            due_idx = min(len(preempt_due_list) - 1, len(in_flight_pool) + picked_cnt)
                            due_age, due_id, due_kind = preempt_due_list[due_idx]
                            old_em = acct_map[due_id].get("email") or due_id
                            if due_kind == "window":
                                if easy_min_h > 0.0:
                                    msg = (
                                        f"易抢窗口提前抢占 ({easy_win_disp}): {old_em} 已运行 {due_age / 3600.0:.1f}h "
                                        f"(满 {easy_min_h:g}h)，启动 {em} 抢占换新并重新计时"
                                    )
                                else:
                                    msg = (
                                        f"易抢窗口强制换新 ({easy_win_disp}): {old_em} 已运行 {due_age / 3600.0:.1f}h，"
                                        f"启动 {em} 抢占新实例（部署就绪后释放旧机）"
                                    )
                            else:
                                msg = (
                                    f"滚动预热: {old_em} 已运行 {due_age / 3600.0:.1f}h "
                                    f"(距 {eff_limit_h:g}h 上限不足 {eff_lead_h:.1f}h)，提前启动下一账号 {em} 抢占"
                                )
                        elif pool_drops:
                            mode_tag = "全池并行" if parallel_mode else "接替"
                            msg = f"滚动断线补位: 当前稳定在线 {len(non_expiring_online)}/{target} 台，自动启动 {em} {mode_tag}抢占"
                        else:
                            mode_tag = "全池并行抢占（达标自动收口）" if parallel_mode else "抢占"
                            msg = f"滚动补位: 当前稳定在线 {len(non_expiring_online)}/{target} 台，自动启动 {em} {mode_tag}"
                        actions_to_run.append((cand, "provision_start", msg))
                        self._cursor = (pool_ids.index(cand) + 1) % n_pool
                        state_dirty = True
                        picked_cnt += 1

                # 3c. Surplus Provisioner Auto-Trim:
                # Once secured capacity (non-expiring online + already-allocated deploying) reaches
                # `target_concurrent`, automatically stop any extra in-pool polling provisioners so
                # parallel racing never overshoots the concurrency cap and burns extra CU.
                # (While below target or in a pre-warm window, parallel racers are left untouched!)
                if secured_cnt >= target and provisioning_only_pool:
                    dep_note = f" + {len(deploying_pool)} 台部署中" if deploying_pool else ""
                    for aid in provisioning_only_pool:
                        if self._can_fire(aid, "provision_stop", ts, cooldown_s=60.0):
                            em = acct_map[aid].get("email") or aid
                            actions_to_run.append(
                                (
                                    aid,
                                    "provision_stop",
                                    f"滚动并发收口: 当前已有 {len(non_expiring_online)} 台稳定在线{dep_note}"
                                    f"（已达目标 {target} 台），自动停止 {em} 多余抢占以防超额烧分",
                                )
                            )

            # 4. Standalone Drop Auto-Reprovision (for accounts outside active rolling pool, or when rolling is OFF)
            if cfg["auto_reprovision_on_drop"]:
                for aid in dropped_ids:
                    if cfg["enabled"] and aid in pool_set:
                        continue
                    a = acct_map.get(aid)
                    if (
                        not a
                        or not a.get("enabled", True)
                        or self._is_auth_unauthorized(a)
                        or self._is_cli_blocked(a)
                        or self._is_session_limit_blocked(a)
                    ):
                        continue
                    if self._can_fire(aid, "provision_start", ts, cooldown_s=60.0):
                        em = a.get("email") or aid
                        actions_to_run.append((aid, "provision_start", f"断线自动重启: {em} 实例意外掉线，已自动重启抢占"))

            # 5. Continuous Anomaly Detection & Auto-Healing
            if cfg.get("auto_heal_anomalies", True):
                queued_aids = {aid for aid, _act, _msg in actions_to_run}
                queued_prov_aids = {aid for aid, act, _msg in actions_to_run if act == "provision_start"}
                queued_non_prov_aids = {aid for aid, act, _msg in actions_to_run if act != "provision_start"}
                for a in accounts_list:
                    aid = a["id"]
                    if not a.get("enabled", True):
                        continue
                    anom = self._evaluate_account_anomaly(
                        a,
                        ts=ts,
                        gateway_enabled=gateway_enabled,
                        gateway_reachable=gateway_reachable,
                        assume_provisioning=(aid in queued_prov_aids),
                    )
                    if not anom:
                        continue
                    code = anom["code"]
                    if code == "idle_keepalive_offline":
                        if aid in queued_non_prov_aids:
                            continue
                    elif aid in queued_aids:
                        continue
                    em = anom["email"]
                    ep = anom.get("endpoint") or ""
                    ka_running = bool((a.get("keepalive") or {}).get("running"))

                    if code == "auth_unauthorized":
                        if bool((a.get("provision") or {}).get("provisioning")) and self._can_fire(
                            aid, "provision_stop", ts, cooldown_s=90.0
                        ):
                            actions_to_run.append(
                                (
                                    aid,
                                    "provision_stop",
                                    f"异常止损: {em} Colab 鉴权失效 (401)，已自动停止无效抢占轮询，请点击「重授权」重新绑定",
                                )
                            )
                    elif code == "cli_exec_error":
                        if bool((a.get("provision") or {}).get("provisioning")) and self._can_fire(
                            aid, "provision_stop", ts, cooldown_s=90.0
                        ):
                            actions_to_run.append(
                                (
                                    aid,
                                    "provision_stop",
                                    f"异常止损: {em} 本地 Colab CLI 无法启动，已停止无效抢占空转，请检查 Colab CLI 路径或杀毒软件拦截",
                                )
                            )
                    elif code == "deploy_failed_online":
                        if not anom["exhausted"]:
                            if self._can_fire(aid, "heal_deploy", ts, cooldown_s=HEAL_DEPLOY_FAILED_COOLDOWN_S):
                                cnt = self._bump_heal_count(aid, ep, ts)
                                actions_to_run.append(
                                    (
                                        aid,
                                        "deploy_now",
                                        f"异常自愈: {em} 实例在线但部署失败，自动重试部署入池 (第 {cnt}/{MAX_HEAL_ATTEMPTS} 次)",
                                    )
                                )
                        elif ka_running and self._can_fire(aid, "keepalive_cleanup", ts, cooldown_s=300.0):
                            actions_to_run.append(
                                (
                                    aid,
                                    "keepalive_cleanup",
                                    f"异常止损: {em} 连续 {MAX_HEAL_ATTEMPTS} 次部署失败，已停止空机保活防止继续空烧积分",
                                )
                            )
                    elif code == "online_not_in_pool":
                        if not anom["exhausted"]:
                            if self._can_fire(aid, "heal_deploy", ts, cooldown_s=HEAL_UNPOOLED_COOLDOWN_S):
                                cnt = self._bump_heal_count(aid, ep, ts)
                                mins = max(1, int(anom.get("since_s") or 0) // 60)
                                actions_to_run.append(
                                    (
                                        aid,
                                        "deploy_now",
                                        f"异常自愈: {em} 实例在线持续 {mins} 分钟未入池，自动触发重部署与隧道重连 (第 {cnt}/{MAX_HEAL_ATTEMPTS} 次)",
                                    )
                                )
                        elif ka_running and self._can_fire(aid, "keepalive_cleanup", ts, cooldown_s=300.0):
                            actions_to_run.append(
                                (
                                    aid,
                                    "keepalive_cleanup",
                                    f"异常止损: {em} 连续 {MAX_HEAL_ATTEMPTS} 次入池失败，已停止空机保活防止继续空烧积分",
                                )
                            )
                    elif code == "idle_keepalive_offline":
                        # Auto-clean idle keepalive when actively provisioning OR confirmed 0-session
                        # (clean poll with error=="") for >= OFFLINE_KA_DEBOUNCE_S (120s).
                        is_prov_now = bool((a.get("provision") or {}).get("provisioning")) or any(
                            q_aid == aid and q_act == "provision_start" for q_aid, q_act, _ in actions_to_run
                        )
                        confirmed_off_s = int(anom.get("since_s") or 0)
                        if (
                            (is_prov_now or (confirmed_off_s >= OFFLINE_KA_DEBOUNCE_S and not self._has_transient_poll_error(a)))
                            and self._can_fire(aid, "keepalive_cleanup", ts, cooldown_s=90.0)
                        ):
                            clean_reason = (
                                f"异常清理: {em} 正在抢占且无在线实例，已自动停止空转保活进程"
                                if is_prov_now
                                else f"异常清理: {em} 已确认无在线实例超过 {max(1, confirmed_off_s // 60)} 分钟，已自动停止空转保活进程"
                            )
                            actions_to_run.append((aid, "keepalive_cleanup", clean_reason))

            if state_dirty:
                self._save_state()

        # Execute dispatched actions outside the scheduler lock so I/O never blocks snapshot reads
        executed: list[dict[str, Any]] = []
        for aid, act, reason in actions_to_run:
            ok = False
            err_msg = ""
            try:
                res = self._run_action(aid, act)
                ok = bool(res.get("ok", True))
                if not ok:
                    err_msg = str(res.get("error") or res.get("message") or "")
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
            with self._lock:
                full_msg = reason if ok else f"{reason} [失败: {err_msg[:80]}]"
                self._log_event(act if ok else "error", full_msg, now=ts)
                self._save_state()
            executed.append({"account_id": aid, "action": act, "ok": ok, "reason": reason, "error": err_msg})
        return executed
