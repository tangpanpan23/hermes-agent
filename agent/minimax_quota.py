"""MiniMax M Plan 额度快照（5 小时窗口 / 周窗口剩余百分比）。

用途
----
给 Hermes 状态栏（`_get_status_bar_fragments`）提供一行额度显示，
让 Tank 随时看到「背后这个模型还剩多少额度」，而不是等到 429 才发现。

数据源
------
1. 优先直连 MiniMax 官方接口 `GET https://api.minimaxi.com/v1/coding_plan/remains`
   （Bearer = MINIMAX_CN_API_KEY，或 ~/.claude/settings.json 的 ANTHROPIC_AUTH_TOKEN）
2. 失败时回落到本机 minimax-router 代理的 `/__router/stats`（如果代理在跑）

设计要点
--------
- **绝不阻塞渲染**：后台线程负责刷新，状态栏只读内存快照（TTL 60s）。
  状态栏每次按键都会重绘，任何网络调用都会卡住输入。
- **失败静默**：拿不到额度就返回 None，状态栏自动不显示这一段，
  绝不让「查额度失败」把整个状态栏搞崩。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

REMAINS_URL = "https://api.minimaxi.com/v1/coding_plan/remains"
ROUTER_URL = os.environ.get("MINIMAX_ROUTER_URL", "http://127.0.0.1:8787")

_CACHE_TTL = 60.0          # 快照有效期（秒）
_FETCH_TIMEOUT = 8.0

_lock = threading.Lock()
_cache: dict[str, Any] = {
    "week_pct": None,          # 周窗口剩余百分比
    "interval_pct": None,      # 5 小时窗口剩余百分比
    "interval_end_ms": None,   # 5 小时窗口重置时刻
    "weekly_end_ms": None,     # 周窗口重置时刻
    "weekly_boost_permille": None,
    "fetched_at": 0.0,
    "error": None,
}
_thread: Optional[threading.Thread] = None


# --------------------------------------------------------------------- key

def _key() -> Optional[str]:
    """找 MiniMax key：环境变量 → ~/.hermes/.env → ~/.claude/settings.json。"""
    for var in ("MINIMAX_CN_API_KEY", "MINIMAX_API_KEY"):
        val = os.environ.get(var, "").strip()
        if val:
            return val

    env_file = Path.home() / ".hermes" / ".env"
    try:
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                if name.strip() in ("MINIMAX_CN_API_KEY", "MINIMAX_API_KEY"):
                    value = value.strip().strip('"').strip("'")
                    if value:
                        return value
    except OSError:
        pass

    settings = Path.home() / ".claude" / "settings.json"
    try:
        if settings.exists():
            data = json.loads(settings.read_text(encoding="utf-8"))
            env = data.get("env") or {}
            for name in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
                value = env.get(name)
                if value:
                    return str(value)
    except (OSError, ValueError):
        pass
    return None


# ------------------------------------------------------------------ fetch

def _fetch_direct(timeout: float = _FETCH_TIMEOUT) -> Optional[dict[str, Any]]:
    key = _key()
    if not key:
        return None
    req = urllib.request.Request(
        REMAINS_URL,
        headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read())
    general = next(
        (m for m in payload.get("model_remains", []) if m.get("model_name") == "general"),
        None,
    )
    if not general:
        return None
    return {
        "week_pct": general.get("current_weekly_remaining_percent"),
        "interval_pct": general.get("current_interval_remaining_percent"),
        "interval_end_ms": general.get("end_time"),
        "weekly_end_ms": general.get("weekly_end_time"),
        "weekly_boost_permille": general.get("weekly_boost_permille"),
    }


def _fetch_from_router() -> Optional[dict[str, Any]]:
    """回落到本地 minimax-router 代理（它自己也在缓存同一份额度）。"""
    try:
        with urllib.request.urlopen(ROUTER_URL + "/__router/stats", timeout=1.5) as resp:
            data = json.loads(resp.read())
    except Exception:
        return None
    quota = data.get("quota") or {}
    week = quota.get("week_pct")
    five = quota.get("interval_pct")
    if week is None and five is None:
        return None
    return {
        "week_pct": week,
        "interval_pct": five,
        "interval_end_ms": quota.get("interval_end_ms"),
        "weekly_end_ms": quota.get("weekly_end_ms"),
        "weekly_boost_permille": quota.get("weekly_boost_permille"),
    }


def _refresh(timeout: Optional[float] = None) -> None:
    try:
        fresh = _fetch_direct(timeout) if timeout else _fetch_direct()
        source = "api"
        if fresh is None:
            fresh = _fetch_from_router()
            source = "router"
    except Exception as exc:                      # noqa: BLE001
        with _lock:
            _cache["error"] = str(exc)[:200]
        fresh = None
        source = None

    if fresh is None:
        # 保留旧快照（可能已过期但仍有参考价值），只记错误
        with _lock:
            _cache["error"] = _cache.get("error") or "quota unavailable"
        return

    with _lock:
        _cache.update(fresh)
        _cache["fetched_at"] = time.time()
        _cache["error"] = None
        _cache["source"] = source


def _refresher() -> None:
    while True:
        try:
            _refresh()
        except Exception:                          # noqa: BLE001
            pass
        time.sleep(_CACHE_TTL)


def _ensure_thread() -> None:
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_refresher, name="minimax-quota", daemon=True)
        _thread.start()


# ------------------------------------------------------------------- API

def get_quota(force: bool = False) -> dict[str, Any]:
    """返回额度快照（纯本地读，不做网络阻塞）。"""
    _ensure_thread()
    with _lock:
        data = dict(_cache)
        age = time.time() - data.get("fetched_at", 0.0)
    if force or data.get("fetched_at", 0.0) == 0:
        # 首次读取：同步刷一次（短超时 3s），否则第一屏永远显示不出额度
        try:
            _refresh(timeout=3.0)
        except Exception:                          # noqa: BLE001
            pass
        with _lock:
            data = dict(_cache)
    elif age > _CACHE_TTL * 3:
        # 缓存太旧 → 起一个临时线程同步刷一次，本线程不等
        threading.Thread(target=_refresh, name="minimax-quota-once", daemon=True).start()
    return data


def _fmt_reset(ms: Any, with_date: bool = False) -> str:
    if not isinstance(ms, (int, float)):
        return ""
    from datetime import datetime, timedelta, timezone

    bj = timezone(timedelta(hours=8))
    when = datetime.fromtimestamp(ms / 1000.0, bj)
    return when.strftime("%m/%d" if with_date else "%H:%M")


def quota_segments() -> list[tuple[str, str]]:
    """返回 [(标签, 文本)]，供状态栏拼片段用。

    标签 = style class（Hermes 状态栏的 class:status-bar-* 系列）。
    额度拿不到时返回空列表 → 状态栏不显示这段。
    """
    data = get_quota()
    five = data.get("interval_pct")
    week = data.get("week_pct")
    if five is None and week is None:
        return []

    out: list[tuple[str, str]] = []

    def style_for(pct: Any, warn: float, crit: float) -> str:
        if not isinstance(pct, (int, float)):
            return "class:status-bar-dim"
        if pct <= crit:
            return "class:status-bar-critical"
        if pct <= warn:
            return "class:status-bar-bad"
        return "class:status-bar-good"

    if isinstance(five, (int, float)):
        reset = _fmt_reset(data.get("interval_end_ms"))
        text = f"MM5h {five:.0f}%"
        if reset:
            text += f"→{reset}"
        out.append((style_for(five, 30, 15), text))

    if isinstance(week, (int, float)):
        reset = _fmt_reset(data.get("weekly_end_ms"), with_date=True)
        text = f"周 {week:.0f}%"
        if reset:
            text += f"→{reset}"
        out.append((style_for(week, 35, 15), text))

    return out
