"""Event-loop owned, bounded public projection of active requests and live global telemetry."""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta
from itertools import islice
import time
from typing import Any

_active: dict[int | str, dict[int, tuple[int, Any, str]]] = {}
_listeners: set[asyncio.Event] = set()
_loop: asyncio.AbstractEventLoop | None = None

# In-memory today totals & sliding 5-minute / 1-minute completion windows.
# Seeded once from the DB on startup/day rollover; never polled per connection.
_RECENT_WINDOW_SEC = 300.0
_RPM_WINDOW_SEC = 60.0
_seeded_day: str = ""
_today_tokens: int = 0
_today_cost_od: float = 0.0
_today_latency_sum: int = 0
_today_latency_count: int = 0
_recent: deque[tuple[float, int]] = deque()
_seed_lock: asyncio.Lock | None = None


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def _wake_listeners() -> None:
    for event in tuple(_listeners):
        event.set()


def change(aid, key, amount):
    _change(aid, key, amount)
    if key.get("group_id"):
        _change(f"g:{key['group_id']}", key, amount)


def _change(aid, key, amount):
    uid = key['user_id']
    users = _active.setdefault(aid, {})
    count, avatar, initial = users.get(uid, (0, (key.get('_history') or ({},))[0].get('avatar'), (key.get('username') or '?')[:1]))
    if count + amount > 0:
        users[uid] = (count + amount, avatar, initial)
    else:
        users.pop(uid, None)
        if not users:
            _active.pop(aid, None)
    if count == 0 or count + amount == 0:
        _wake_listeners()


def _prune_recent(now_mono: float) -> None:
    cutoff = now_mono - _RECENT_WINDOW_SEC
    while _recent and _recent[0][0] < cutoff:
        _recent.popleft()


def _apply_completion(tokens: int, cost_od: float, latency_ms: int, day_str: str) -> None:
    global _seeded_day, _today_tokens, _today_cost_od, _today_latency_sum, _today_latency_count
    if _seeded_day and _seeded_day != day_str:
        _seeded_day = day_str
        _today_tokens = 0
        _today_cost_od = 0.0
        _today_latency_sum = 0
        _today_latency_count = 0
    _today_tokens += max(0, int(tokens or 0))
    _today_cost_od = round(_today_cost_od + max(0.0, float(cost_od or 0.0)), 8)
    lat = max(0, int(latency_ms or 0))
    if lat > 0:
        _today_latency_sum += lat
        _today_latency_count += 1
    now_mono = time.monotonic()
    _prune_recent(now_mono)
    _recent.append((now_mono, lat))
    _wake_listeners()


def record_completion(*, tokens: int = 0, cost_od: float = 0.0, latency_ms: int = 0) -> None:
    """Thread-safe hook invoked after gateway_usage_logs commit."""
    from . import db
    day_str = db.today_str()
    loop = _loop
    if loop is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(_apply_completion, int(tokens or 0), float(cost_od or 0.0), int(latency_ms or 0), day_str)
            return
        except RuntimeError:
            pass
    _apply_completion(int(tokens or 0), float(cost_od or 0.0), int(latency_ms or 0), day_str)


def _load_seed_snapshot() -> tuple[str, int, float, int, int, list[tuple[float, int]]]:
    from . import db
    now_dt = db.now_cn()
    day_str = now_dt.strftime("%Y-%m-%d")
    day_start = f"{day_str} 00:00:00"
    recent_start = (now_dt - timedelta(seconds=int(_RECENT_WINDOW_SEC))).strftime("%Y-%m-%d %H:%M:%S")
    now_epoch = now_dt.timestamp()
    now_mono = time.monotonic()
    with db.db() as conn:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens,
                COALESCE(SUM(cost_od), 0) AS cost_od,
                COALESCE(SUM(CASE WHEN latency_ms > 0 THEN latency_ms ELSE 0 END), 0) AS lat_sum,
                COALESCE(SUM(CASE WHEN latency_ms > 0 THEN 1 ELSE 0 END), 0) AS lat_cnt
            FROM gateway_usage_logs
            WHERE created_at >= ?
            """,
            (day_start,),
        ).fetchone()
        recent_rows = conn.execute(
            """
            SELECT created_at, latency_ms
            FROM gateway_usage_logs
            WHERE created_at >= ?
            ORDER BY id ASC
            """,
            (recent_start,),
        ).fetchall()
    samples: list[tuple[float, int]] = []
    for r in recent_rows:
        try:
            dt = datetime.strptime(str(r[0])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=db.TZ)
            age = max(0.0, now_epoch - dt.timestamp())
            if age <= _RECENT_WINDOW_SEC:
                samples.append((now_mono - age, max(0, int(r[1] or 0))))
        except ValueError:
            continue
    return (
        day_str,
        int(row[0] or 0),
        round(float(row[1] or 0.0), 8),
        int(row[2] or 0),
        int(row[3] or 0),
        samples,
    )


async def _ensure_seeded() -> None:
    global _seeded_day, _today_tokens, _today_cost_od, _today_latency_sum, _today_latency_count, _seed_lock
    from . import db
    today = db.today_str()
    if _seeded_day == today:
        return
    if _seed_lock is None:
        _seed_lock = asyncio.Lock()
    async with _seed_lock:
        today = db.today_str()
        if _seeded_day == today:
            return
        try:
            day_str, tokens, cost_od, lat_sum, lat_cnt, samples = await asyncio.to_thread(_load_seed_snapshot)
        except Exception:
            _seeded_day = today
            return
        _seeded_day = day_str
        _today_tokens = tokens
        _today_cost_od = cost_od
        _today_latency_sum = lat_sum
        _today_latency_count = lat_cnt
        _recent.clear()
        for sample in samples:
            _recent.append(sample)


def global_summary(now_mono: float | None = None) -> dict[str, Any]:
    """Build compact, public-safe global live telemetry for the top header."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    _prune_recent(now)

    # Deduplicate active callers across all account ids (ignore group mirror keys "g:*").
    unique_users: dict[int, tuple[Any, str]] = {}
    for aid, users in _active.items():
        if isinstance(aid, str):
            continue
        for uid, (_cnt, avatar, initial) in users.items():
            if uid not in unique_users:
                unique_users[uid] = (avatar, initial)
    count = len(unique_users)
    faces = [dict(src=a, initial=i) for a, i in islice(unique_users.values(), 3)]
    if count > 3:
        faces = faces[:2]

    rpm_cutoff = now - _RPM_WINDOW_SEC
    rpm = 0
    recent_lat_sum = 0
    recent_lat_cnt = 0
    for ts, lat in _recent:
        if ts >= rpm_cutoff:
            rpm += 1
        if lat > 0:
            recent_lat_sum += lat
            recent_lat_cnt += 1

    if recent_lat_cnt > 0:
        avg_ms = round(recent_lat_sum / recent_lat_cnt)
    elif _today_latency_count > 0:
        avg_ms = round(_today_latency_sum / _today_latency_count)
    else:
        avg_ms = 0

    return {
        "count": count,
        "faces": faces,
        "tokens": int(_today_tokens),
        "cost_od": round(float(_today_cost_od), 4),
        "avg_ms": int(avg_ms),
        "rpm": int(rpm),
    }


def reset_telemetry() -> None:
    """Reset in-memory telemetry (for isolated unit tests)."""
    global _seeded_day, _today_tokens, _today_cost_od, _today_latency_sum, _today_latency_count, _seed_lock
    _seeded_day = ""
    _today_tokens = 0
    _today_cost_od = 0.0
    _today_latency_sum = 0
    _today_latency_count = 0
    _seed_lock = None
    _recent.clear()


def visible_groups(user):
    from . import db
    with db.db() as conn:
        return {f"g:{r[0]}" for r in conn.execute("""
            SELECT id FROM account_groups g WHERE enabled=1 AND
            (?=1 OR visibility='public' OR EXISTS (SELECT 1 FROM group_user_access a
             WHERE a.group_id=g.id AND a.user_id=?))""", (user["role"]=="superadmin",user["id"]))}


async def publish(ws, user, accounts, watch, event):
    await _ensure_seeded()
    event.set()
    _listeners.add(event)
    previous = None
    allowed = set()
    last_groups = None
    refresh_at = 0
    try:
        while True:
            if _recent:
                try:
                    await asyncio.wait_for(event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
            else:
                await event.wait()
            await asyncio.sleep(.1)
            event.clear()
            await _ensure_seeded()
            groups = frozenset(i for i in _active if isinstance(i,str)) if watch.is_set() else frozenset()
            now = asyncio.get_running_loop().time()
            if groups != last_groups or now >= refresh_at:
                allowed = await asyncio.to_thread(visible_groups, user) if groups else set()
                last_groups = groups
                refresh_at = now + 5
            rows = {}
            for aid, users in _active.items():
                if (aid not in groups or aid not in allowed) if isinstance(aid,str) else not accounts:
                    continue
                faces = [dict(src=a, initial=i) for _, a, i in islice(users.values(), 3)]
                rows[aid] = dict(count=len(users), faces=faces[:2] if len(users)>3 else faces)
            summary = global_summary()
            payload = (rows, summary)
            if payload != previous:
                await ws.send_json(dict(type='activity', rows=rows, summary=summary))
                previous = payload
    finally:
        _listeners.discard(event)
