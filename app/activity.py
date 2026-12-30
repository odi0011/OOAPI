"""Event-loop owned, bounded public projection of active requests."""
import asyncio
from itertools import islice

_active = {}
_listeners = set()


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
        for event in _listeners:
            event.set()


def visible_groups(user):
    from . import db
    with db.db() as conn:
        return {f"g:{r[0]}" for r in conn.execute("""
            SELECT id FROM account_groups g WHERE enabled=1 AND
            (?=1 OR visibility='public' OR EXISTS (SELECT 1 FROM group_user_access a
             WHERE a.group_id=g.id AND a.user_id=?))""", (user["role"]=="superadmin",user["id"]))}


async def publish(ws, user, accounts, watch, event):
    event.set()
    _listeners.add(event)
    previous = None
    allowed = set()
    last_groups = None
    refresh_at = 0
    try:
        while True:
            await event.wait()
            await asyncio.sleep(.1)
            event.clear()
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
            if rows != previous:
                await ws.send_json(dict(type='activity', rows=rows))
                previous = rows
    finally:
        _listeners.discard(event)
