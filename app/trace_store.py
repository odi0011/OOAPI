"""Opt-in owner diagnostics, bounded independently from gateway accounting."""
import json
import logging
import queue
import re
import threading
import time
import zlib
from fastapi.responses import StreamingResponse
from . import client_detect, db, gateway_db
from .gateway_errors import redact_text

_jobs = queue.Queue(maxsize=12)
_limit = 4 * 1024 * 1024
_secret = re.compile(r'authorization|cookie|api[_-]?key|password|passwd|secret|access[_-]?token|refresh[_-]?token|private[_-]?key|credential|^token$', re.I)
_inline = re.compile(r'(?i)\b(?:bearer\s+[^\s"\']+|sk-[\w.-]{8,}|(?:api[_-]?key|password|authorization|cookie|secret|access_token)\s*[:=]\s*[^\s,;]+)')


def clean(value):
    if isinstance(value, dict):
        return {k: '[redacted]' if _secret.search(k) else clean(v) for k,v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, str):
        return redact_text(_inline.sub('[redacted]', value))
    return value


def _save(uid, log_id, data):
    raw = data['response']
    if isinstance(raw, bytes):
        data['response'] = json.loads(raw)
    else:
        events = []
        for chunk in raw:
            for line in (chunk.decode() if isinstance(chunk,bytes) else chunk).splitlines():
                if line.startswith('data:'):
                    try:
                        events.append(json.loads(line[5:]))
                    except ValueError:
                        events.append(line[5:].strip())
                elif line.strip():
                    events.append(line)
        data['response'] = events
    packed = json.dumps(clean(data), ensure_ascii=False, separators=(',',':')).encode()
    if len(packed) > 2*_limit:
        return
    sealed = gateway_db._vault(create=True).encrypt(zlib.compress(packed, 3))
    with db.db() as conn:
        conn.execute("INSERT INTO test_traces(log_id,owner,expires,payload) VALUES(?,?,?,?) ON CONFLICT(log_id) DO UPDATE SET owner=excluded.owner,expires=excluded.expires,payload=excluded.payload",
                     (log_id,uid,int(time.time())+86400,sealed))
        conn.execute("DELETE FROM test_traces WHERE expires<=?",(time.time(),))
        conn.execute("DELETE FROM test_traces WHERE log_id IN (SELECT log_id FROM test_traces ORDER BY log_id DESC LIMIT 9223372036854775807 OFFSET 200)")


def read_admin(log_id):
    with db.db() as conn:
        row = conn.execute("SELECT payload FROM test_traces WHERE log_id=? AND expires>?",
                           (log_id,time.time())).fetchone()
    return json.loads(zlib.decompress(gateway_db._vault_decrypt(row[0]))) if row else None


def _worker():
    while True:
        try:
            try:
                job = _jobs.get(timeout=300)
            except queue.Empty:
                with db.db() as conn:
                    conn.execute("DELETE FROM test_traces WHERE expires<=?",(time.time(),))
                continue
            try:
                _save(*job)
            finally:
                _jobs.task_done()
                del job
        except Exception:
            logging.exception('Test trace persistence failed')


def start():
    threading.Thread(target=_worker,daemon=True,name='test-traces').start()


def attach(response, key, body, request):
    if not key.get('trace_enabled'):
        return response
    if len(getattr(request, '_body', b'')) > _limit:
        return response
    client = dict(key.get("_client") or client_detect.extract_client(request))
    def submit(output):
        if not key.get('_log_id'):
            return
        try:
            _jobs.put_nowait((key['user_id'],key['_log_id'],dict(client=client,request=body,
                reply=key.get('_reply',''),response=output,status=response.status_code)))
        except queue.Full:
            logging.warning('Test trace queue full')
    if isinstance(response, StreamingResponse):
        source = response.body_iterator
        async def forward():
            parts = []
            size = 0
            async for chunk in source:
                yield chunk
                size += len(chunk)
                if size <= _limit:
                    parts.append(chunk)
                elif parts:
                    parts.clear()
            if size <= _limit:
                submit(parts)
        response.body_iterator = forward()
    elif len(response.body) <= _limit:
        submit(response.body)
    return response
