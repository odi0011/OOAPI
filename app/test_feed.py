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


def publish(aid, text, done=False, run_id=None, model=None):
    loop = _loop
    if loop and not loop.is_closed():
        loop.call_soon_threadsafe(_deliver, aid, dict(model=model, text=text[:400], done=done, runId=run_id))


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
