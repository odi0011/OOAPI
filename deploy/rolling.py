"""Linux rolling gateway. One listening socket survives worker replacements."""
import asyncio
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

DEFAULT_DRAIN_TIMEOUT_SEC = 120.0
HEALTH_PATH = "/healthz"
HEALTH_ACCEPT_STATUSES = frozenset({"ok", "degraded"})
HEALTH_TIMEOUT_SEC = 8.0
HEALTH_ATTEMPTS = 3
HEALTH_RETRY_INTERVAL_SEC = 1.0
CANDIDATE_TIMEOUT_SEC = 60.0


def health_response_ok(status, body):
    """Pure candidate health decision: HTTP 200 with JSON status ok/degraded."""
    if status != 200:
        return False
    if isinstance(body, (bytes, bytearray)):
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return False
    if isinstance(body, str):
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            return False
    elif isinstance(body, dict):
        payload = body
    else:
        return False
    return isinstance(payload, dict) and payload.get("status") in HEALTH_ACCEPT_STATUSES


def drain_timeout_seconds(value=None):
    """Return the configured drain timeout in seconds (default 120)."""
    if value is None:
        raw = os.getenv("ODAI_DRAIN_TIMEOUT_SEC", str(DEFAULT_DRAIN_TIMEOUT_SEC))
    else:
        raw = value
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_DRAIN_TIMEOUT_SEC
    if seconds <= 0:
        return DEFAULT_DRAIN_TIMEOUT_SEC
    return seconds


def drain_expired(now, deadline):
    """Pure helper: whether a draining worker's deadline has been reached."""
    return now >= deadline


def prune_draining(draining, now):
    """Drop exited workers and kill workers past their drain deadline."""
    active = []
    for proc, deadline in draining:
        if proc.poll() is not None:
            continue
        if drain_expired(now, deadline):
            print(
                "draining worker %s exceeded drain timeout; killing" % proc.pid,
                flush=True,
            )
            proc.kill()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            continue
        active.append((proc, deadline))
    return active


def worker():
    import uvicorn

    shared = socket.socket(fileno=int(sys.argv[2]))
    control = socket.socket(fileno=int(sys.argv[3]))

    def probe(port):
        last = "no response"
        for attempt in range(HEALTH_ATTEMPTS):
            client = None
            try:
                client = http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=HEALTH_TIMEOUT_SEC
                )
                client.request("GET", HEALTH_PATH)
                response = client.getresponse()
                body = response.read()
                if health_response_ok(response.status, body):
                    return
                last = "status %s" % response.status
            except (OSError, http.client.HTTPException) as exc:
                last = type(exc).__name__
            finally:
                if client is not None:
                    client.close()
            if attempt + 1 < HEALTH_ATTEMPTS:
                time.sleep(HEALTH_RETRY_INTERVAL_SEC)
        # 3 attempts x (8s timeout + 1s pause) fits inside the 60s launch timeout.
        raise RuntimeError("candidate failed health check (%s)" % last)

    class Candidate(uvicorn.Server):
        async def startup(self, sockets=None):
            private = socket.socket()
            private.bind(("127.0.0.1", 0))
            await super().startup(sockets=[private])
            if self.should_exit:
                return
            await asyncio.to_thread(probe, private.getsockname()[1])
            loop = asyncio.get_running_loop()

            def protocol():
                return self.config.http_protocol_class(
                    config=self.config, server_state=self.server_state,
                    app_state=self.lifespan.state, _loop=loop)

            public = await loop.create_server(protocol, sock=shared, backlog=2048)
            self.servers[0].close()
            self.servers.append(public)
            control.sendall(b"1")
            control.close()

    Candidate(uvicorn.Config("app.main:app", lifespan="on", access_log=False,
                             proxy_headers=os.getenv("ODAI_LOCAL_NGINX") == "1", forwarded_allow_ips="127.0.0.1", timeout_graceful_shutdown=None)).run()


def supervise():
    root = Path.cwd()
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((os.getenv("ODAI_HOST", "0.0.0.0"), int(os.getenv("ODAI_PORT", "80"))))
    listener.listen(2048)
    stopping = False
    pending = True
    current = None
    draining = []
    drain_timeout = drain_timeout_seconds()
    marker = root / ".draining"
    marker.unlink(missing_ok=True)

    def handle(sig, frame):
        nonlocal stopping, pending
        if sig == signal.SIGHUP:
            pending = True
        else:
            stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, handle)

    def launch(path):
        reader, writer = socket.socketpair()
        with reader, writer:
            child = subprocess.Popen(
                [sys.executable, "-m", "deploy.rolling", "worker",
                 str(listener.fileno()), str(writer.fileno())],
                cwd=path, pass_fds=(listener.fileno(), writer.fileno()),
                env=dict(os.environ, ODAI_ROLLING="1"))
            writer.close()
            reader.settimeout(CANDIDATE_TIMEOUT_SEC)
            try:
                if reader.recv(1) == b"1" and child.poll() is None:
                    return child
            except OSError:
                pass
            child.kill()
            child.wait()
            raise RuntimeError("candidate failed health check")

    try:
        while not stopping:
            draining[:] = prune_draining(draining, time.monotonic())
            if not draining and marker.exists():
                marker.unlink()
            if current and current.poll() is not None:
                raise RuntimeError("active worker stopped")
            if pending and draining:
                pending = False
                print("release rejected: previous worker draining", flush=True)
            if pending and not draining:
                pending = False
                child = None
                try:
                    release = (root / ("candidate" if current else "active")).resolve(strict=True)
                    tmp = root / ".next"
                    tmp.unlink(missing_ok=True)
                    tmp.symlink_to(release)
                    child = launch(release)
                    if current:
                        marker.touch()
                    tmp.replace(root / "active")
                except Exception as exc:
                    tmp.unlink(missing_ok=True)
                    if child:
                        child.terminate()
                        draining.append((child, time.monotonic() + drain_timeout))
                    if not current:
                        raise
                    print("release rejected:", exc, flush=True)
                else:
                    if current:
                        current.terminate()
                        draining.append((current, time.monotonic() + drain_timeout))
                    current = child
                    print("serving", release, current.pid, flush=True)
            time.sleep(.1)
    finally:
        listener.close()
        if current and current.poll() is None:
            current.terminate()
            draining.append((current, time.monotonic() + drain_timeout))
        while draining:
            draining[:] = prune_draining(draining, time.monotonic())
            if draining:
                time.sleep(.05)
        marker.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:] and sys.argv[1] == "worker":
        worker()
    else:
        supervise()
