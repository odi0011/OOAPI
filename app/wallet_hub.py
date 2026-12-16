"""Change-driven wallet push. Never poll SQLite per connected browser."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

log = logging.getLogger('signin_panel.wallet')
_loop: asyncio.AbstractEventLoop | None = None
_clients: dict[int, set[asyncio.Queue[dict[str, Any]]]] = {}
_pending: set[int] = set()
_flush_scheduled = False


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def register(user_id: int, queue: asyncio.Queue[dict[str, Any]]) -> None:
    _clients.setdefault(user_id, set()).add(queue)


def unregister(user_id: int, queue: asyncio.Queue[dict[str, Any]]) -> None:
    clients = _clients.get(user_id)
    if clients:
        clients.discard(queue)
        if not clients:
            _clients.pop(user_id, None)


def snapshot(user_id: int) -> dict[str, Any]:
    from . import db, platform_db

    totals = platform_db.user_totals(user_id)
    currency = (db.load_settings().get('gateway') or {}).get('currency_name') or 'OD币'
    return {**totals, 'currency_name': currency}


def notify(user_id: int | None) -> None:
    """Call after commit from any thread. Coalesce bursts per user."""
    loop = _loop
    if not user_id or loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(_queue, int(user_id))
    except RuntimeError:
        pass


def _queue(user_id: int) -> None:
    global _flush_scheduled
    _pending.add(user_id)
    if _flush_scheduled:
        return
    _flush_scheduled = True
    asyncio.create_task(_flush())


def _deliver(user_id: int, payload: dict[str, Any]) -> None:
    for queue in tuple(_clients.get(user_id, ())):
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass


async def _flush() -> None:
    global _flush_scheduled
    await asyncio.sleep(0.025)
    pending = list(_pending)
    _pending.clear()
    _flush_scheduled = False
    for user_id in pending:
        if user_id not in _clients:
            continue
        try:
            data = await asyncio.to_thread(snapshot, user_id)
            _deliver(user_id, {'type': 'wallet', **data, 'ts': int(time.time())})
        except Exception as exc:
            log.warning('wallet push failed user=%s type=%s', user_id, type(exc).__name__)
