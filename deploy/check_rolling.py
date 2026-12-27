"""Run on Linux with the gateway venv. No production service or data involved."""
import http.client
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time


def check(condition):
    if not condition:
        raise AssertionError("rolling check failed")


def wait_for(fn):
    for _ in range(200):
        try:
            if fn():
                return
        except OSError:
            pass
        time.sleep(.05)
    raise TimeoutError(fn)


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    script = Path(__file__).with_name("rolling.py").resolve()
    for version in ("A", "B", "bad"):
        folder = root / version
        (folder / "app").mkdir(parents=True)
        (folder / "deploy").mkdir()
        shutil.copy(script, folder / "deploy")
        (folder / "app/main.py").write_text("""
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse, Response
import asyncio
from pathlib import Path
app = FastAPI()
v = Path.cwd().name

@app.get("/")
def home():
    return Response(v)

@app.get("/healthz")
def healthz():
    if v == "bad":
        return JSONResponse({"status": "error"}, status_code=503)
    return {"status": "ok"}

@app.get("/stream")
async def stream():
    async def chunks():
        yield v
        while not Path("../finish").exists():
            await asyncio.sleep(.05)
        yield v + "-done"
    return StreamingResponse(chunks())
""")
    (root / "active").symlink_to(root / "A")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    def get(path="/"):
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        client.request("GET", path)
        return client.getresponse()

    def switch(name):
        link = root / "candidate"
        link.unlink(missing_ok=True)
        link.symlink_to(root / name)
        proc.send_signal(signal.SIGHUP)

    proc = subprocess.Popen([sys.executable, script], cwd=root,
                            env=dict(os.environ, ODAI_HOST="127.0.0.1", ODAI_PORT=str(port)),
                            start_new_session=True)
    try:
        wait_for(lambda: get().read() == b"A")
        stream = get("/stream")
        check(stream.read(1) == b"A")
        switch("B")
        wait_for(lambda: (root / "active").resolve().name == "B")
        time.sleep(.25)
        check(all(get().read() == b"B" for _ in range(20)))
        (root / "finish").touch()
        check(stream.read() == b"A-done")
        wait_for(lambda: not (root / ".draining").exists())
        switch("bad")
        wait_for(lambda: (root / ".next").is_symlink())
        wait_for(lambda: not (root / ".next").is_symlink())
        check(get().read() == b"B")
        switch("A")
        wait_for(lambda: (root / "active").resolve().name == "A")
        time.sleep(.25)
        check(get().read() == b"A")
        print("PASS stream drain, 20 new requests, failed health probe, rollback")
    finally:
        (root / "finish").touch()
        proc.terminate()
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
