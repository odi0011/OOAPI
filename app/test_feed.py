"""One bounded, coalescing stream for the account cards on a dashboard."""
import asyncio
import json
import time

_loop = None
_active = {}
_clients = {}


def bind(loop):
    global _loop
    _loop = loop


def publish(aid, text, done=False, run_id=None, model=None, *, run=None):
    loop = _loop
    if loop and not loop.is_closed():
        item = dict(model=model, text=text[:400], done=done, runId=run_id)
        if done and run_id and run and run.get("kind") == "chat":
            item["run"] = {k:run.get(k) for k in ("id","kind","trigger","status","duration_ms")}
            item["run"].update(time=run.get("created_at"), model=model, message=text[:300])
            item["auth_paused"] = bool(run.get("auth_paused"))
            item["dispatch_paused"] = bool(run.get("dispatch_paused"))
        loop.call_soon_threadsafe(_deliver, aid, item)


def _deliver(aid, item):
    if item['done']:
        _active.pop(aid, None)
    else:
        _active[aid] = item
    for wake, pending in _clients.items():
        pending[aid] = item
        wake.set()


async def events(allowed=None):
    wake = asyncio.Event()
    pending = dict(_active)
    _clients[wake] = pending
    deadline = time.monotonic() + 120
    try:
        yield 'retry: 1000\n\n'
        wake.set()
        while time.monotonic() < deadline:
            try:
                await asyncio.wait_for(wake.wait(), 15)
            except asyncio.TimeoutError:
                yield ': keepalive\n\n'
                continue
            wake.clear()
            payload = json.dumps({k:v for k,v in pending.items() if allowed is None or k in allowed}, ensure_ascii=False)
            pending.clear()
            yield 'data: ' + payload + '\n\n'
            await asyncio.sleep(.045)
    finally:
        _clients.pop(wake, None)
