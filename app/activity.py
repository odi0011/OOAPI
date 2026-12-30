"""Event-loop owned, bounded public projection of active requests and global telemetry."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from itertools import islice
import logging
import os
from pathlib import Path
import time
from typing import Any

_active: dict[int | str, dict[int, tuple[int, Any, str]]] = {}
_listeners: set[asyncio.Event] = set()
_loop: asyncio.AbstractEventLoop | None = None
_changed: asyncio.Event | None = None
_publisher: asyncio.Task | None = None
_projection = None

# All log timestamps are in Asia/Shanghai, with one-second precision.
_RECENT_WINDOW_SEC = 300
_RPM_WINDOW_SEC = 60
_seeded_day = ""
_today_tokens = 0
_today_cost_units = 0
_OD = 100_000_000
# second -> [completed requests, sum of positive latencies, number of positive latencies]
_recent: dict[int, list[int]] = {}
_pending: list | None = None
_seed_id = 0
_retry_at = 0.0
_recheck_drain = False


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def _wake_listeners() -> None:
    if _changed is not None:
        _changed.set()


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


def _add_bucket(second: int, requests: int, elapsed: int, samples: int) -> None:
    bucket = _recent.setdefault(second, [0, 0, 0])
    bucket[0] += requests
    bucket[1] += elapsed
    bucket[2] += samples
    if len(_recent) > _RECENT_WINDOW_SEC:
        del _recent[min(_recent)]


def _apply_completion(usage_id, created_at, tokens, cost_units, latency_ms) -> None:
    global _today_tokens, _today_cost_units, _retry_at
    from . import db
    if _pending is not None:
        _pending.append((usage_id, created_at, tokens, cost_units, latency_ms))
        return
    # A seed can already include a commit whose event-loop callback was queued.
    if usage_id and usage_id <= _seed_id:
        # PostgreSQL sequences allocate before commit. A smaller ID may have
        # committed after our snapshot. Coalesce ambiguous callbacks into one
        # delayed reconciliation rather than guessing or double counting.
        if usage_id < _seed_id and not _retry_at:
            _retry_at = time.monotonic() + 5
            _wake_listeners()
        return
    if created_at[:10] == _seeded_day:
        _today_tokens += tokens
        _today_cost_units += cost_units
    second = int(datetime.fromisoformat(created_at).replace(tzinfo=db.TZ).timestamp())
    _add_bucket(second, 1, latency_ms, int(latency_ms > 0))
    _wake_listeners()


def record_completion(*, tokens=0, cost_od=0.0, latency_ms=0, usage_id=0, created_at=None) -> None:
    """After commit, use exactly the timestamp and charge persisted by the gateway."""
    from . import db
    args = (usage_id, created_at or db.now_str(), max(0, int(tokens)),
            round(float(cost_od) * _OD), max(0, int(latency_ms)))
    loop = _loop
    if loop is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(_apply_completion, *args)
            return
        except RuntimeError:
            pass
    _apply_completion(*args)


def _load_seed_snapshot():
    """One indexed statement, at most 300 recent seconds and one older daily total."""
    from . import db
    now = db.now_cn()
    day = now.strftime("%Y-%m-%d")
    start = day + " 00:00:00"
    recent = (now - timedelta(seconds=_RECENT_WINDOW_SEC - 1)).strftime("%Y-%m-%d %H:%M:%S")
    with db.db() as conn:
        rows = conn.execute("""
            SELECT CASE WHEN created_at >= ? THEN created_at ELSE '' END AS stamp,
                   MAX(id), SUM(prompt_tokens + completion_tokens), SUM(cost_od),
                   COUNT(*), SUM(CASE WHEN latency_ms > 0 THEN latency_ms ELSE 0 END),
                   SUM(CASE WHEN latency_ms > 0 THEN 1 ELSE 0 END)
            FROM gateway_usage_logs
            WHERE created_at >= ? AND created_at < ?
            GROUP BY 1
        """, (recent, min(start, recent), (now + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00"))).fetchall()
    tokens = units = last_id = 0
    buckets = {}
    for stamp, uid, tok, cost, count, elapsed, samples in rows:
        last_id = max(last_id, int(uid))
        if not stamp or stamp >= start:
            tokens += int(tok or 0)
            units += round(float(cost or 0) * _OD)
        if stamp:
            epoch = int(datetime.fromisoformat(stamp).replace(tzinfo=db.TZ).timestamp())
            buckets[epoch] = [int(count), int(elapsed), int(samples)]
    return day, last_id, tokens, units, buckets


def _draining() -> bool:
    return bool(os.environ.get("ODAI_ROLLING")) and (Path(__file__).resolve().parents[2] / ".draining").exists()


async def _ensure_seeded() -> bool:
    """Called by the single shared publisher, never once per WebSocket."""
    global _seeded_day, _today_tokens, _today_cost_units, _seed_id, _pending, _retry_at, _recheck_drain
    from . import db
    today = db.today_str()
    if time.monotonic() < _retry_at:
        return _seeded_day == today
    if not _retry_at and _seeded_day == today and (not _recheck_drain or _draining()):
        return True
    _pending = []
    try:
        # An old rolling worker may finish billing after this worker first connects.
        draining = _draining()
        day, _seed_id, _today_tokens, _today_cost_units, buckets = await asyncio.to_thread(_load_seed_snapshot)
        _seeded_day = day
        _recent.clear()
        _recent.update(buckets)
        _recheck_drain = draining
        _retry_at = 0
    except Exception:
        logging.getLogger(__name__).exception("Could not seed header usage")
        _retry_at = time.monotonic() + 5
    finally:
        pending, _pending = _pending, None
        for completion in pending:
            _apply_completion(*completion)
    return _seeded_day == db.today_str()


def global_summary(now_mono: float | None = None, *, at: datetime | None = None) -> dict[str, Any]:
    """Build one public snapshot, with work bounded independently of RPM."""
    from . import db
    now = (at or db.now_cn()).timestamp()
    if now_mono is not None:
        now += now_mono - time.monotonic()
    now = int(now)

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

    rpm = elapsed = samples = 0
    for second, (calls, total, valid) in list(_recent.items()):
        age = now - second
        if age >= _RECENT_WINDOW_SEC:
            del _recent[second]
            continue
        if age < _RPM_WINDOW_SEC:
            rpm += calls
        elapsed += total
        samples += valid
    return {
        "count": count,
        "faces": faces,
        "tokens": _today_tokens,
        "cost_od": _today_cost_units / _OD,
        "avg_ms": round(elapsed / samples) if samples else 0,
        "rpm": rpm,
    }


def reset_telemetry() -> None:
    """Reset in-memory telemetry (for isolated unit tests)."""
    global _seeded_day, _today_tokens, _today_cost_units, _seed_id, _retry_at, _recheck_drain
    _seeded_day = ""
    _today_tokens = _today_cost_units = _seed_id = _retry_at = 0
    _recheck_drain = False
    _recent.clear()


def visible_groups(user):
    from . import db
    with db.db() as conn:
        return {f"g:{r[0]}" for r in conn.execute("""
            SELECT id FROM account_groups g WHERE enabled=1 AND
            (?=1 OR visibility='public' OR EXISTS (SELECT 1 FROM group_user_access a
             WHERE a.group_id=g.id AND a.user_id=?))""", (user["role"]=="superadmin",user["id"]))}


def _next_refresh(now: datetime) -> float:
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    delay = (midnight - now).total_seconds()
    epoch = now.timestamp()
    for second in _recent:
        age = epoch - second
        expiry = _RPM_WINDOW_SEC if age < _RPM_WINDOW_SEC else _RECENT_WINDOW_SEC
        delay = min(delay, expiry - age)
    if _retry_at:
        delay = min(delay, _retry_at - time.monotonic())
    if _recheck_drain:
        delay = min(delay, 5)
    if any(isinstance(aid, str) for aid in _active):
        delay = min(delay, 5)  # preserve the group permission refresh while callers are active
    return max(.05, delay)


async def _publish_changes():
    """Coalesce activity and expiry timers once across all connected clients."""
    global _projection
    from . import db
    while _listeners:
        _changed.clear()
        ready = await _ensure_seeded()
        now = db.now_cn()
        if ready and _seeded_day != now.strftime("%Y-%m-%d"):
            continue
        rows = {}
        for aid, users in _active.items():
            faces = [dict(src=a, initial=i) for _, a, i in islice(users.values(), 3)]
            rows[aid] = dict(count=len(users), faces=faces[:2] if len(users) > 3 else faces)
        _projection = (rows, global_summary(at=now) if ready else None)
        for event in tuple(_listeners):
            event.set()
        try:
            await asyncio.wait_for(_changed.wait(), timeout=_next_refresh(now))
        except asyncio.TimeoutError:
            continue
        if _listeners:
            await asyncio.sleep(.2)


async def publish(ws, user, accounts, watch, event):
    global _changed, _publisher, _projection
    _listeners.add(event)
    if _publisher is None or _publisher.done():
        _projection = None
        _changed = asyncio.Event()
        _publisher = asyncio.create_task(_publish_changes())
    elif _projection is not None:
        event.set()
    previous = None
    allowed = set()
    last_groups = None
    refresh_at = 0
    try:
        while True:
            await event.wait()
            event.clear()
            if _projection is None:
                continue
            active, summary = _projection
            groups = frozenset(i for i in active if isinstance(i, str)) if watch.is_set() else frozenset()
            now = asyncio.get_running_loop().time()
            if groups != last_groups or now >= refresh_at:
                allowed = await asyncio.to_thread(visible_groups, user) if groups else set()
                last_groups = groups
                refresh_at = now + 5
            rows = {aid: row for aid, row in active.items()
                    if (aid in groups and aid in allowed if isinstance(aid, str) else accounts)}
            payload = (rows, summary)
            if payload != previous:
                await ws.send_json(dict(type='activity', rows=rows, summary=summary))
                previous = payload
    finally:
        _listeners.discard(event)
        if not _listeners:
            _wake_listeners()
