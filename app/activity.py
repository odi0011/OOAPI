"""Event-loop owned, bounded public projection of active requests."""
import asyncio

_active = {}
_listeners = set()


def change(aid, key, amount):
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


async def publish(ws):
    event = asyncio.Event()
    event.set()
    _listeners.add(event)
    try:
        while True:
            await event.wait()
            await asyncio.sleep(.1)
            event.clear()
            rows = {}
            for aid, users in _active.items():
                faces = [dict(src=a, initial=i) for _, a, i in list(users.values())[:3]]
                rows[aid] = dict(count=len(users), faces=faces[:2] if len(users)>3 else faces)
            await ws.send_json(dict(type='activity', rows=rows))
    finally:
        _listeners.discard(event)
