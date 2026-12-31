"""Opt-in owner diagnostics, bounded independently from gateway accounting."""
import json
import logging
import queue
import os
import secrets
import re
import threading
import time
import zlib
from fastapi.responses import StreamingResponse
from . import client_detect, db, gateway_db, gateway_media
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


_marker = b"trace-v1:"
_cache_bytes = 256 * 1024 * 1024


def _trace_dir():
    path = db.DATA_DIR / "diagnostic-traces"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError("Invalid diagnostics cache")
    return path


def _write_cache(sealed):
    # Only ciphertext touches disk. The pointer becomes visible at DB commit.
    name = secrets.token_hex(24)
    path = _trace_dir() / name
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(sealed)
    return _marker + name.encode("ascii")


def _read_cache(marker):
    name = marker[len(_marker):]
    if not re.fullmatch(rb"[a-f0-9]{48}", name):
        return None
    try:
        fd = os.open(_trace_dir() / name.decode("ascii"), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as f:
            return f.read(3 * _limit)
    except OSError:
        # A backup or a new host can have a pointer but no ephemeral cache.
        return None


def _sweep(now):
    if not db.pg.configured():
        return
    path = _trace_dir()
    files = []
    for item in path.iterdir():
        if not re.fullmatch("[a-f0-9]{48}", item.name) or item.is_symlink():
            continue
        try:
            stat = item.stat()
        except FileNotFoundError:
            continue
        files.append((stat.st_mtime_ns, item, stat.st_size))
    if not files:
        return
    # Scan before querying to protect writers in other rolling workers. A
    # short grace period also covers files awaiting their metadata commit.
    with db.db() as conn:
        live = {bytes(r[0]) for r in conn.execute(
            "SELECT payload FROM test_traces WHERE expires>? AND length(payload)=?",
            (int(now), len(_marker)+48))}
    used = 0
    for stamp, item, size in sorted(files, reverse=True):
        marker = _marker + item.name.encode("ascii")
        if marker in live and used + size <= _cache_bytes:
            used += size
        elif marker in live or stamp < (now-120)*1_000_000_000:
            item.unlink(missing_ok=True)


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
    if db.pg.configured():
        sealed = _write_cache(sealed)
    with db.db() as conn:
        conn.execute("INSERT INTO test_traces(log_id,owner,expires,payload) VALUES(?,?,?,?) ON CONFLICT(log_id) DO UPDATE SET owner=excluded.owner,expires=excluded.expires,payload=excluded.payload",
                     (log_id,uid,int(time.time())+86400,sealed))
        conn.execute("DELETE FROM test_traces WHERE expires<=?",(time.time(),))
        conn.execute("DELETE FROM test_traces WHERE log_id IN (SELECT log_id FROM test_traces ORDER BY log_id DESC LIMIT 9223372036854775807 OFFSET 200)")


def read_admin(log_id):
    with db.db() as conn:
        row = conn.execute("SELECT payload FROM test_traces WHERE log_id=? AND expires>?",
                           (log_id,time.time())).fetchone()
    if not row or not row[0]:
        return None
    sealed = bytes(row[0])
    if sealed.startswith(_marker):
        sealed = _read_cache(sealed)
    if not sealed:
        return None
    try:
        return json.loads(zlib.decompress(gateway_db._vault_decrypt(sealed)))
    except Exception:
        logging.warning("Cannot read encrypted diagnostics for log %s", log_id)
        return None


def _worker():
    next_sweep = 0.0
    while True:
        try:
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + 30
                _sweep(time.time())
            try:
                job = _jobs.get(timeout=60)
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
    body = gateway_media.trace_copy(body)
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
