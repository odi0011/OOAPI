"""Persistent ChatGPT browser login and OAuth grant maintenance.

Each OpenAI subscription account gets an isolated persistent Chrome profile.
When an OAuth token family is revoked (``token_revoked`` /
``refresh_token_invalidated``), ODAI can reopen that profile, log in with the
stored email/password/TOTP credentials when needed, and complete the official
Codex OAuth PKCE flow to obtain a fresh, self-owned refresh-token family.

The browser is driven through the Chrome DevTools Protocol using the
``websockets`` dependency already present in the runtime.  A real headed Chrome
under Xvfb is used because headless automation is frequently challenged by the
ChatGPT login edge.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from . import openai_subscription

try:
    from websockets.sync.client import connect as _ws_connect
except Exception:  # pragma: no cover - optional runtime capability
    _ws_connect = None


class BrowserAuthError(Exception):
    def __init__(self, message: str, *, status_code: int = 502, code: str = "browser_auth_failed") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


_CHROME_CANDIDATES = (
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/opt/google/chrome/google-chrome",
    "/opt/odai-chrome/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)
_XVFB_CANDIDATES = ("/usr/bin/Xvfb", "/usr/local/bin/Xvfb")
_CALLBACK_PREFIX = "http://localhost:1455/auth/callback"
_PROFILE_LOCKS: dict[str, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()
_BROWSER_SLOT = threading.Lock()
_DISPLAY_GUARD = threading.Lock()
_ACTIVE_DISPLAYS: set[int] = set()


def _tool_path(env_name: str, candidates: tuple[str, ...], name: str) -> str | None:
    explicit = str(os.environ.get(env_name) or "").strip()
    if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
        return explicit
    found = shutil.which(name)
    if found:
        return found
    for path in candidates:
        if Path(path).is_file() and os.access(path, os.X_OK):
            return path
    return None


def chrome_path() -> str | None:
    return _tool_path("ODAI_CHROME_PATH", _CHROME_CANDIDATES, "google-chrome") or _tool_path(
        "ODAI_CHROME_PATH", _CHROME_CANDIDATES, "chromium"
    )


def xvfb_path() -> str | None:
    return _tool_path("ODAI_XVFB_PATH", _XVFB_CANDIDATES, "Xvfb")


def browser_available() -> bool:
    return bool(_ws_connect and chrome_path() and xvfb_path())


def profile_root() -> Path:
    explicit = str(os.environ.get("ODAI_CHATGPT_PROFILE_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    from . import db

    return Path(db.DATA_DIR) / "chatgpt-profiles"


def profile_dir(account_id: int) -> Path:
    return profile_root() / str(int(account_id))


def _spawn_owned(args, **kwargs):
    # Do not use preexec_fn in a multithreaded ASGI process. The child installs
    # the Linux parent death signal before exec and closes the fork/exec race.
    if sys.platform.startswith("linux"):
        bootstrap = (
            "import ctypes,os,signal,sys;"
            "rc=ctypes.CDLL(None).prctl(1,signal.SIGTERM,0,0,0);"
            "rc==0 and os.getppid()==int(sys.argv[1]) or sys.exit(125);"
            "os.execv(sys.argv[2],sys.argv[2:])"
        )
        args = [sys.executable, "-I", "-c", bootstrap, str(os.getpid()), *args]
    return subprocess.Popen(args, **kwargs)


@contextmanager
def _profile_lease(profile):
    import fcntl
    with (profile / ".odai-owner").open("a+b") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BrowserAuthError("账户浏览器正在使用", status_code=409, code="browser_auth_busy") from None
        # Legacy workers have no lease. Never remove Chrome's singleton files.
        lock = profile / "SingletonLock"
        if lock.is_symlink():
            pid = os.readlink(lock).rsplit("-", 1)[-1]
            if pid.isdigit() and Path("/proc", pid).exists():
                raise BrowserAuthError("账户浏览器仍在运行", status_code=409, code="browser_auth_busy")
        yield


def _profile_lock(profile: Path) -> threading.Lock:
    key = str(profile.resolve())
    with _PROFILE_LOCKS_GUARD:
        lock = _PROFILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROFILE_LOCKS[key] = lock
        return lock


@contextmanager
def _exclusive_profile(profile: Path):
    root = profile.parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(profile, 0o700)
    except OSError:
        pass
    lock = _profile_lock(profile)
    if not lock.acquire(timeout=180):
        raise BrowserAuthError("ChatGPT 登录会话正在维护，请稍后重试", status_code=409, code="browser_auth_busy")
    try:
        with _profile_lease(profile):
            yield profile
    finally:
        lock.release()


def _totp(secret: str, digits: int = 6, period: int = 30) -> str:
    cleaned = "".join(ch for ch in str(secret or "").upper() if ch.isalnum())
    if not cleaned:
        raise BrowserAuthError("账户缺少有效的 TOTP 密钥", status_code=400, code="browser_login_unavailable")
    padding = "=" * (-len(cleaned) % 8)
    try:
        key = base64.b32decode(cleaned + padding)
    except Exception:
        raise BrowserAuthError("账户 TOTP 密钥格式无效", status_code=400, code="browser_login_unavailable") from None
    counter = int(time.time()) // period
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(value).zfill(digits)


def _proxy_config(proxy: str | None) -> tuple[str | None, tuple[str, str] | None]:
    """Return a credential-free Chrome proxy flag and optional Basic auth pair."""
    raw = str(proxy or "").strip()
    if not raw:
        return None, None
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme in ("socks5h", "socks5"):
        scheme = "socks5"
    elif scheme not in ("http", "https", "socks4"):
        raise BrowserAuthError("账户代理节点协议不受浏览器支持", status_code=503, code="proxy_unavailable")
    if not parsed.hostname:
        raise BrowserAuthError("账户代理节点格式无效", status_code=503, code="proxy_unavailable")
    try:
        port = parsed.port
    except ValueError:
        raise BrowserAuthError("账户代理节点端口无效", status_code=503, code="proxy_unavailable") from None
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    server = f"{scheme}://{host}" + (f":{port}" if port else "")
    auth = None
    if parsed.username is not None:
        auth = (unquote(parsed.username), unquote(parsed.password or ""))
    return server, auth


def _pick_display() -> str:
    with _DISPLAY_GUARD:
        for number in range(90, 140):
            if number in _ACTIVE_DISPLAYS:
                continue
            if Path(f"/tmp/.X{number}-lock").exists() or Path(f"/tmp/.X11-unix/X{number}").exists():
                continue
            _ACTIVE_DISPLAYS.add(number)
            return f":{number}"
    raise BrowserAuthError("无法为浏览器分配虚拟显示", status_code=503, code="browser_unavailable")


def _release_display(display: str) -> None:
    try:
        number = int(display.lstrip(":"))
    except (TypeError, ValueError):
        return
    with _DISPLAY_GUARD:
        _ACTIVE_DISPLAYS.discard(number)


class _CDP:
    def __init__(self, ws_url: str, timeout: float = 35.0, *, proxy_auth: tuple[str, str] | None = None) -> None:
        if _ws_connect is None:
            raise BrowserAuthError("当前运行环境缺少 websockets 浏览器驱动", status_code=503, code="browser_unavailable")
        self._ws_context = None
        self.ws = None
        connection = None
        try:
            connection = _ws_connect(ws_url, max_size=None, open_timeout=15)
            self.ws = connection.__enter__()
            self._ws_context = connection
        except TimeoutError as exc:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            raise BrowserAuthError("浏览器响应超时", status_code=504, code="browser_timeout") from exc
        except Exception as exc:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
            raise BrowserAuthError("浏览器连接已断开", status_code=502, code="browser_disconnected") from exc
        self.timeout = timeout
        self.proxy_auth = proxy_auth
        self._next_id = 0
        self._ignored: set[int] = set()
        self.callback_url = ""
        self.request_failed: list[str] = []

    def close(self) -> None:
        context, self._ws_context = self._ws_context, None
        if context is None:
            return
        try:
            context.__exit__(None, None, None)
        except Exception:
            pass

    def _send(self, method: str, params: dict[str, Any] | None = None, *, wait: bool = True,
              timeout: float | None = None) -> Any:
        self._next_id += 1
        request_id = self._next_id
        payload = json.dumps({"id": request_id, "method": method, "params": params or {}},
                             separators=(",", ":"))
        try:
            self.ws.send(payload)
        except Exception as exc:
            raise BrowserAuthError("浏览器连接已断开", status_code=502, code="browser_disconnected") from exc
        if not wait:
            self._ignored.add(request_id)
            return None
        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserAuthError("浏览器响应超时", status_code=504, code="browser_timeout")
            try:
                message = json.loads(self.ws.recv(timeout=remaining))
            except TimeoutError:
                raise BrowserAuthError("浏览器响应超时", status_code=504, code="browser_timeout") from None
            except Exception as exc:
                raise BrowserAuthError("浏览器连接已断开", status_code=502, code="browser_disconnected") from exc
            if message.get("id") == request_id:
                if "error" in message:
                    raise BrowserAuthError(f"浏览器协议错误（{method}）", status_code=502,
                                           code="browser_protocol_error")
                return message.get("result") or {}
            if message.get("id") in self._ignored:
                continue
            if "method" in message:
                self._handle_event(message)

    def _handle_event(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "Fetch.requestPaused":
            url = str(params.get("request", {}).get("url") or "")
            if url.startswith(_CALLBACK_PREFIX):
                if not self.callback_url:
                    self.callback_url = url
                self._send("Fetch.fulfillRequest", {
                    "requestId": params.get("requestId"),
                    "responseCode": 200,
                    "responseHeaders": [{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
                    "body": base64.b64encode(b"<!doctype html><title>ODAI auth complete</title>OK").decode("ascii"),
                }, wait=False)
            else:
                self._send("Fetch.continueRequest", {"requestId": params.get("requestId")}, wait=False)
        elif method == "Fetch.authRequired":
            challenge = params.get("authChallenge") or {}
            auth = self.proxy_auth
            if auth and str(challenge.get("source") or "") in ("Proxy", "Server"):
                response = {
                    "response": "ProvideCredentials",
                    "username": auth[0],
                    "password": auth[1],
                }
            else:
                response = {"response": "CancelAuth"}
            self._send("Fetch.continueWithAuth", {
                "requestId": params.get("requestId"),
                "authChallengeResponse": response,
            }, wait=False)
        elif method == "Network.loadingFailed":
            error = str(params.get("errorText") or "")
            if error:
                self.request_failed.append(error[:80])

    def poll(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                message = json.loads(self.ws.recv(timeout=remaining))
            except TimeoutError:
                return
            except Exception as exc:
                raise BrowserAuthError("浏览器连接已断开", status_code=502, code="browser_disconnected") from exc
            if "method" in message:
                self._handle_event(message)

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        return self._send(method, params, timeout=timeout)

    def evaluate(self, expression: str) -> Any:
        result = self._send("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        })
        if result.get("exceptionDetails"):
            raise BrowserAuthError("浏览器页面脚本执行失败", status_code=502, code="browser_script_error")
        remote = result.get("result") or {}
        return remote.get("value")

    def navigate(self, url: str, timeout: float = 35.0) -> None:
        self._send("Page.navigate", {"url": url}, timeout=20)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.poll(0.25)
            try:
                state = self.evaluate("document.readyState")
                if state in ("interactive", "complete"):
                    return
            except BrowserAuthError:
                pass
            time.sleep(0.2)
        raise BrowserAuthError("浏览器页面加载超时", status_code=504, code="browser_timeout")

    def url(self) -> str:
        try:
            return str(self.evaluate("location.href") or "")
        except BrowserAuthError:
            return ""

    def host_path(self) -> tuple[str, str]:
        try:
            parsed = urlsplit(self.url())
            return parsed.hostname or "", parsed.path or ""
        except Exception:
            return "", ""

    def body_text(self, limit: int = 4000) -> str:
        try:
            return str(self.evaluate("document.body ? document.body.innerText.slice(0,%d) : ''" % limit) or "")
        except BrowserAuthError:
            return ""

    def wait_for(self, predicate: Callable[[], bool], timeout: float, description: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.poll(0.2)
            try:
                if predicate():
                    return
            except BrowserAuthError:
                pass
            time.sleep(0.25)
        raise BrowserAuthError(f"等待{description}超时", status_code=504, code="browser_timeout")

    def wait_selector(self, selector: str, timeout: float = 35.0) -> bool:
        js = """(() => { const el=document.querySelector(%s); if(!el) return false;
          const r=el.getBoundingClientRect(), s=getComputedStyle(el);
          return r.width>0 && r.height>0 && s.visibility!=='hidden' && s.display!=='none'; })()""" % json.dumps(selector)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.poll(0.2)
            try:
                if self.evaluate(js):
                    return True
            except BrowserAuthError:
                pass
            time.sleep(0.25)
        return False

    def _click_matching(self, pattern: str, *, click: bool) -> str:
        js = """(() => {
          const rx=new RegExp(%s,'i');
          const visible=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none'};
          const candidates=[...document.querySelectorAll('button,a,[role=button],input[type=submit]')].filter(visible);
          for(const el of candidates){
            const t=(el.innerText||el.value||el.getAttribute('aria-label')||'').replace(/\\s+/g,' ').trim();
            if(rx.test(t)){ if(%s) el.click(); return t.slice(0,80); }
          }
          const all=[...document.querySelectorAll('button *,a *,[role=button] *,span,div')].filter(visible);
          for(const el of all){
            const t=(el.innerText||'').replace(/\\s+/g,' ').trim();
            if(t && rx.test(t) && ![...el.children].some(ch=>rx.test((ch.innerText||'').trim()))){
              if(%s){ const target=el.closest('button,a,[role=button]')||el; target.click(); }
              return t.slice(0,80);
            }
          }
          return '';
        })()""" % (json.dumps(pattern), "true" if click else "false", "true" if click else "false")
        try:
            return str(self.evaluate(js) or "")
        except BrowserAuthError:
            return ""

    def click_text(self, pattern: str) -> str:
        return self._click_matching(pattern, click=True)

    def has_text_button(self, pattern: str) -> bool:
        return bool(self._click_matching(pattern, click=False))

    def fill(self, selector: str, value: str) -> bool:
        focused = self.evaluate("""(() => { const el=document.querySelector(%s);
          if(!el) return false; el.focus(); if (el.select) el.select(); return true; })()""" % json.dumps(selector))
        if not focused:
            return False
        self._send("Input.insertText", {"text": str(value)})
        return True

    def press_enter(self) -> None:
        for kind in ("keyDown", "keyUp"):
            self._send("Input.dispatchKeyEvent", {
                "type": kind, "key": "Enter", "code": "Enter", "text": "\r" if kind == "keyDown" else "",
                "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
            })

    def cookies(self, url: str) -> list[dict[str, Any]]:
        try:
            result = self._send("Network.getCookies", {"urls": [url]})
            return list(result.get("cookies") or [])
        except BrowserAuthError:
            return []


class _Browser:
    def __init__(self, profile: Path, proxy: str | None = None, *, startup_timeout: float = 30.0) -> None:
        chrome = chrome_path()
        xvfb = xvfb_path()
        if not chrome:
            raise BrowserAuthError("未安装 Chrome/Chromium，无法维护 ChatGPT 登录态", status_code=503,
                                   code="browser_unavailable")
        if not xvfb:
            raise BrowserAuthError("未安装 Xvfb，无法运行 ChatGPT 持久登录浏览器", status_code=503,
                                   code="browser_unavailable")
        self.profile = profile
        self.proxy = proxy
        self.chrome_bin = chrome
        self.xvfb_bin = xvfb
        self.display = _pick_display()
        self.xvfb_proc: subprocess.Popen[bytes] | None = None
        self.chrome_proc: subprocess.Popen[bytes] | None = None
        self.cdp: _CDP | None = None
        try:
            proxy_flag, proxy_auth = _proxy_config(proxy)
        except Exception:
            _release_display(self.display)
            raise
        self._proxy_auth = proxy_auth
        try:
            self._start(startup_timeout, proxy_flag)
        except Exception:
            self.close()
            raise

    def _start(self, startup_timeout: float, proxy_flag: str | None) -> None:
        self.xvfb_proc = _spawn_owned(
            [self.xvfb_bin, self.display, "-screen", "0", "1440x1000x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        env = dict(os.environ, DISPLAY=self.display)
        for stale in ("DevToolsActivePort",):
            try:
                (self.profile / stale).unlink()
            except OSError:
                pass
        args = [
            self.chrome_bin, "--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage",
            "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled", "--remote-debugging-port=0",
            f"--user-data-dir={self.profile}", "--window-size=1366,900",
            "--lang=en-US", "--noerrdialogs", "--disable-background-networking",
            "--disable-component-update", "--disable-sync",
        ]
        if proxy_flag:
            args.append(f"--proxy-server={proxy_flag}")
        args.append("about:blank")
        self.chrome_proc = _spawn_owned(
            args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        port = 0
        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if self.chrome_proc.poll() is not None:
                break
            port_file = self.profile / "DevToolsActivePort"
            if port_file.is_file():
                lines = port_file.read_text(errors="replace").splitlines()
                if lines and lines[0].isdigit():
                    port = int(lines[0])
                    break
            time.sleep(0.15)
        if not port:
            self.close()
            raise BrowserAuthError("ChatGPT 浏览器启动失败", status_code=503, code="browser_unavailable")
        ws_url = ""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3).read()
                tabs = json.loads(raw)
                for tab in tabs:
                    if tab.get("type") == "page" and tab.get("webSocketDebuggerUrl"):
                        ws_url = str(tab["webSocketDebuggerUrl"])
                        break
            except Exception:
                pass
            if ws_url:
                break
            time.sleep(0.2)
        if not ws_url:
            self.close()
            raise BrowserAuthError("ChatGPT 浏览器调试端口不可用", status_code=503, code="browser_unavailable")
        self.cdp = _CDP(ws_url, proxy_auth=self._proxy_auth)
        self.cdp.call("Page.enable")
        self.cdp.call("Runtime.enable")
        self.cdp.call("Network.enable")
        self.cdp.call("Fetch.enable", {
            "patterns": [{"urlPattern": _CALLBACK_PREFIX + "*", "requestStage": "Request"}],
            "handleAuthRequests": True,
        })

    def close(self) -> None:
        cdp, self.cdp = self.cdp, None
        if cdp is not None:
            try:
                cdp.call("Browser.close", timeout=4)
            except Exception:
                pass
            cdp.close()
        for proc in (self.chrome_proc, self.xvfb_proc):
            if proc is None:
                continue
            try:
                proc.wait(timeout=4)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=2)
                    except Exception:
                        pass
        self.chrome_proc = None
        self.xvfb_proc = None
        _release_display(self.display)

    def __enter__(self) -> _CDP:
        assert self.cdp is not None
        return self.cdp

    def __exit__(self, *args: Any) -> None:
        self.close()


def _has_session_cookie(cdp: _CDP) -> bool:
    cookies = cdp.cookies("https://chatgpt.com")
    return any(str(c.get("name") or "").startswith("__Secure-next-auth.session-token") for c in cookies)


def _wait_auth_ready(cdp: _CDP, timeout: float = 45.0) -> None:
    def ready() -> bool:
        host, _ = cdp.host_path()
        if host != "auth.openai.com":
            return False
        body = cdp.body_text(1200)
        if "Just a moment" in body or "Performing security verification" in body:
            return False
        return bool(cdp.evaluate("""(() => {
          const sels=['input[type=password]','input[name=code]','input[type=email]'];
          if(sels.some(s=>{const e=document.querySelector(s);if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0})) return true;
          return /Continue with password|Enter your password|Check your inbox|Check your authenticator/i.test(document.body?document.body.innerText:'');
        })()"""))
    cdp.wait_for(ready, timeout, "OpenAI 登录页")


def _wait_chatgpt_ready(cdp: _CDP, timeout: float = 45.0) -> None:
    def ready() -> bool:
        host, _ = cdp.host_path()
        if host != "chatgpt.com":
            return False
        body = cdp.body_text(2000)
        if "Just a moment" in body or "Performing security verification" in body:
            return False
        return bool(cdp.evaluate("""(() => {
          const t=document.body?document.body.innerText:'';
          return /Log in|Log out|New chat|What's on your mind|What can I help|Settings|Profile/i.test(t);
        })()"""))
    cdp.wait_for(ready, timeout, "ChatGPT 首页")


def _visible(cdp: _CDP, selector: str) -> bool:
    js = """(() => { const el=document.querySelector(%s); if(!el) return false;
      const r=el.getBoundingClientRect(), s=getComputedStyle(el);
      return r.width>0 && r.height>0 && s.visibility!=='hidden' && s.display!=='none'; })()""" % json.dumps(selector)
    try:
        return bool(cdp.evaluate(js))
    except BrowserAuthError:
        return False


def _session_email(cdp: _CDP) -> str:
    js = """Promise.race([
      fetch('/api/auth/session',{cache:'no-store'})
        .then(r=>r.ok?r.json():null)
        .then(d=>String((d&&d.user&&d.user.email)||''))
        .catch(()=>''),
      new Promise(resolve=>setTimeout(()=>resolve(''),5000))
    ])"""
    try:
        return str(cdp.evaluate(js) or "").strip().lower()
    except BrowserAuthError:
        return ""


def _verify_session_email(cdp: _CDP, expected_email: str) -> bool:
    expected = str(expected_email or "").strip().lower()
    if not expected:
        return True
    actual = _session_email(cdp)
    return not actual or actual == expected


def _login_with_password(cdp: _CDP, email: str, password: str, totp_secret: str) -> None:
    if not email or not password:
        raise BrowserAuthError("账户缺少邮箱或密码，无法自动重新登录", status_code=400, code="browser_login_unavailable")
    cdp.navigate("https://chatgpt.com/")
    _wait_chatgpt_ready(cdp, 60)
    if _has_session_cookie(cdp) and not cdp.has_text_button(r"^Log in$"):
        if _session_email(cdp) == str(email).strip().lower():
            return
        # Existing browser session is not the configured login identity.
        try:
            cdp.call("Network.clearBrowserCookies")
        except BrowserAuthError:
            pass
        cdp.navigate("https://chatgpt.com/")
        _wait_chatgpt_ready(cdp, 60)
    clicked = cdp.click_text(r"^Log in$")
    if not clicked:
        for _ in range(4):
            cdp.poll(0.5)
            clicked = cdp.click_text(r"^Log in$")
            if clicked:
                break
    if not clicked:
        raise BrowserAuthError("ChatGPT 登录入口未出现登录按钮", status_code=502, code="browser_login_failed")

    # Newer ChatGPT landing pages show an inline email dialog on chatgpt.com
    # before handing off to auth.openai.com; older flows navigate directly.
    email_submitted = False

    def login_entry_ready() -> bool:
        host, _ = cdp.host_path()
        if host == "auth.openai.com":
            return True
        if _visible(cdp, "input[type=email]"):
            return True
        return False

    cdp.wait_for(login_entry_ready, 45, "ChatGPT 登录页")
    if _visible(cdp, "input[type=email]") and not _visible(cdp, "input[type=password]"):
        if not cdp.fill("input[type=email]", email):
            raise BrowserAuthError("无法填写 ChatGPT 登录邮箱", status_code=502, code="browser_login_failed")
        cdp.press_enter()
        email_submitted = True

    login_error: list[BrowserAuthError] = []

    def password_step_ready() -> bool:
        host, path = cdp.host_path()
        if host == "chatgpt.com" and _has_session_cookie(cdp):
            return True
        if _visible(cdp, "input[type=password]"):
            return True
        if _visible(cdp, "input[name=code]"):
            return True
        if cdp.has_text_button(r"Continue with password"):
            cdp.click_text(r"Continue with password")
            return False
        body = cdp.body_text(700).lower()
        if any(text in body for text in ("incorrect email", "invalid email", "account not found", "no account found")):
            login_error.append(BrowserAuthError("ChatGPT 登录邮箱无效", status_code=401, code="browser_login_failed"))
            return True
        if ("check your inbox" in body or ("verification code" in body and "authenticator" not in body)
                and not email_submitted):
            login_error.append(BrowserAuthError(
                "ChatGPT 登录要求邮箱验证码，当前凭据仅支持 TOTP 验证",
                status_code=400, code="browser_login_unavailable",
            ))
            return True
        return False

    cdp.wait_for(password_step_ready, 60, "OpenAI 登录密码页")
    if login_error:
        raise login_error[0]
    if cdp.host_path()[0] == "chatgpt.com" and _has_session_cookie(cdp):
        return
    if not _visible(cdp, "input[name=code]"):
        if not cdp.wait_selector("input[type=password]", 10):
            if cdp.has_text_button(r"Continue with password"):
                cdp.click_text(r"Continue with password")
            if not cdp.wait_selector("input[type=password]", 20):
                raise BrowserAuthError("ChatGPT 登录未出现密码输入页", status_code=502, code="browser_login_failed")
        if not cdp.fill("input[type=password]", password):
            raise BrowserAuthError("无法填写 ChatGPT 登录密码", status_code=502, code="browser_login_failed")
        cdp.press_enter()

    mfa_error: list[BrowserAuthError] = []

    def next_step() -> bool:
        host, path = cdp.host_path()
        if host == "chatgpt.com" and _has_session_cookie(cdp):
            return True
        if _visible(cdp, "input[name=code]"):
            return True
        body = cdp.body_text(500).lower()
        if any(text in body for text in ("incorrect password", "wrong password", "invalid password")):
            mfa_error.append(BrowserAuthError("ChatGPT 登录密码无效", status_code=401, code="browser_login_failed"))
            return True
        if "check your inbox" in body or ("verification code" in body and "authenticator" not in body):
            mfa_error.append(BrowserAuthError(
                "ChatGPT 登录要求邮箱验证码，当前凭据仅支持 TOTP 验证",
                status_code=400, code="browser_login_unavailable",
            ))
            return True
        return False

    cdp.wait_for(next_step, 60, "ChatGPT 登录下一步")
    if mfa_error:
        raise mfa_error[0]
    if cdp.host_path()[0] == "chatgpt.com" and _has_session_cookie(cdp):
        return
    host, path = cdp.host_path()
    body = cdp.body_text(1200).lower()
    if "mfa" not in path and "authenticator" not in body:
        raise BrowserAuthError("ChatGPT 登录要求邮箱验证码，当前凭据仅支持 TOTP 验证",
                               status_code=400, code="browser_login_unavailable")
    if not cdp.wait_selector("input[name=code]", 15):
        raise BrowserAuthError("ChatGPT 登录未出现双重验证输入框", status_code=502, code="browser_login_failed")
    if not cdp.fill("input[name=code]", _totp(totp_secret)):
        raise BrowserAuthError("无法填写 ChatGPT 双重验证码", status_code=502, code="browser_login_failed")
    cdp.press_enter()
    cdp.wait_for(lambda: cdp.host_path()[0] == "chatgpt.com" and _has_session_cookie(cdp), 80, "ChatGPT 登录完成")
    cdp.poll(1.2)
    if not _verify_session_email(cdp, email):
        raise BrowserAuthError("ChatGPT 登录得到非预期账号，已拒绝保存", status_code=409, code="account_mismatch")


def _complete_oauth_via_browser(cdp: _CDP, proxy: str | None, *, timeout: float = 90.0) -> dict[str, Any]:
    authorize_url, pending = openai_subscription.start_auth()
    verifier = pending["verifier"]
    state = pending["state"]
    cdp.callback_url = ""
    cdp.call("Fetch.enable", {
        "patterns": [{"urlPattern": _CALLBACK_PREFIX + "*", "requestStage": "Request"}],
        "handleAuthRequests": True,
    })
    try:
        cdp.navigate("https://chatgpt.com/")
        cdp.poll(1.2)
        cdp.navigate(authorize_url)
        deadline = time.monotonic() + timeout
        last_click = 0.0
        login_since = None
        while time.monotonic() < deadline and not cdp.callback_url:
            cdp.poll(0.35)
            if cdp.callback_url:
                break
            host, path = cdp.host_path()
            body = cdp.body_text(900)
            if "Just a moment" in body or "Performing security verification" in body:
                time.sleep(0.8)
                continue
            if host == "auth.openai.com" and path.rstrip("/") == "/log-in" and _visible(cdp, "input[type=email]"):
                login_since = login_since or time.monotonic()
                if time.monotonic() - login_since >= 5:
                    raise BrowserAuthError("OAuth 要求重新登录", status_code=401, code="oauth_login_required")
                continue
            login_since = None
            if host == "auth.openai.com" and ("choose-an-account" in path or "Welcome back" in body):
                if time.monotonic() - last_click > 2.5:
                    if cdp.click_text(r"Select account"):
                        last_click = time.monotonic()
            elif host == "auth.openai.com":
                if time.monotonic() - last_click > 2.5:
                    if cdp.click_text(r"Authorize|Allow|Approve|Accept"):
                        last_click = time.monotonic()
            elif host == "localhost":
                # The callback request should have been intercepted; force a retry if not.
                if time.monotonic() - last_click > 2.5:
                    cdp.navigate(authorize_url)
                    last_click = time.monotonic()
            else:
                time.sleep(0.4)
        if not cdp.callback_url:
            raise BrowserAuthError("自动完成 Codex OAuth 授权超时", status_code=504, code="browser_oauth_timeout")
        parsed = urlsplit(cdp.callback_url)
        query = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items() if v}
        if query.get("state") != state:
            raise BrowserAuthError("OAuth 回调 state 校验失败", status_code=502, code="browser_oauth_failed")
        code = str(query.get("code") or "")
        if not code:
            raise BrowserAuthError("OAuth 回调未返回授权码", status_code=502, code="browser_oauth_failed")
    finally:
        try:
            cdp.call("Fetch.disable")
        except Exception:
            pass
    try:
        return openai_subscription.exchange_code(code, verifier, proxy=proxy)
    except openai_subscription.SubscriptionError as exc:
        raise BrowserAuthError(exc.message, status_code=exc.status_code, code=exc.code) from None


def browser_oauth_bundle(
    profile: Path,
    *,
    proxy: str | None = None,
    email: str = "",
    password: str = "",
    totp_secret: str = "",
) -> dict[str, Any]:
    if not browser_available():
        raise BrowserAuthError("当前运行环境未启用持久登录浏览器", status_code=503, code="browser_unavailable")
    if not _BROWSER_SLOT.acquire(timeout=120):
        raise BrowserAuthError("其他账户正在维护 ChatGPT 登录态，请稍后重试", status_code=503, code="browser_busy")
    try:
        with _exclusive_profile(profile):
            def authorize(directory):
                with _Browser(directory, proxy) as cdp:
                    _login_with_password(cdp, email, password, totp_secret)
                    return _complete_oauth_via_browser(cdp, proxy)

            try:
                return authorize(profile)
            except BrowserAuthError as exc:
                if exc.code != "oauth_login_required" or not proxy:
                    raise
            # A valid web session does not imply a valid OAuth session. Leave
            # the persistent profile untouched and use one clean grant flow.
            with tempfile.TemporaryDirectory(prefix=".grant-", dir=profile.parent) as tmp:
                return authorize(Path(tmp))
    finally:
        _BROWSER_SLOT.release()


def reauthenticate_account(account_id: int, *, proxy: str | None = None) -> dict[str, Any]:
    """Open the account's persistent browser profile and mint a fresh OAuth grant."""
    from . import chat, db

    secret = db.get_account_secret(account_id)
    if not secret or secret.get("app") != db.OPENAI_APP:
        raise BrowserAuthError("ChatGPT 订阅账户不存在", status_code=404, code="account_not_found")
    credential = secret.get("credential") or {}
    if credential.get("auth_mode") != "chatgpt_oauth":
        raise BrowserAuthError("仅 ChatGPT 订阅账户支持浏览器重登", status_code=400, code="browser_login_unavailable")
    resolved_proxy = proxy
    if resolved_proxy is None:
        try:
            resolved_proxy = chat._official_proxy(secret)
        except chat.ChatError as exc:
            raise BrowserAuthError(exc.message, status_code=exc.details.get("status_code", 503),
                                   code=exc.details.get("code", "proxy_unavailable")) from None
    owner = f"browser:{os.getpid()}:{threading.get_ident()}"
    if not db.claim_official_oauth_refresh(account_id, owner, ttl=600):
        raise BrowserAuthError("ChatGPT 授权正在刷新，请稍后重试", status_code=503, code="credential_refresh_pending")
    try:
        secret = db.get_account_secret(account_id)
        if not secret or secret.get("app") != db.OPENAI_APP:
            raise BrowserAuthError("ChatGPT 订阅账户不存在", status_code=404, code="account_not_found")
        credential = secret.get("credential") or {}
        if credential.get("auth_mode") != "chatgpt_oauth":
            raise BrowserAuthError("仅 ChatGPT 订阅账户支持浏览器重登", status_code=400, code="browser_login_unavailable")
        email = str(credential.get("login_email") or credential.get("email") or "").strip()
        password = str(credential.get("login_password") or "")
        totp_secret = str(credential.get("totp_secret") or "")
        if not email or not password:
            raise BrowserAuthError("账户未配置 ChatGPT 邮箱登录密码，无法自动重登", status_code=400,
                                   code="browser_login_unavailable")
        if not totp_secret:
            raise BrowserAuthError("账户未配置 ChatGPT TOTP 密钥，无法自动重登", status_code=400,
                                   code="browser_login_unavailable")
        bundle = browser_oauth_bundle(
            profile_dir(account_id), proxy=resolved_proxy,
            email=email, password=password, totp_secret=totp_secret,
        )
        expected_account = str(credential.get("account_id") or "")
        if expected_account and str(bundle.get("account_id") or "") != expected_account:
            raise BrowserAuthError("重新登录得到的 ChatGPT 账号与原账户不一致，已拒绝保存", status_code=409,
                                   code="account_mismatch")
        expected_id = secret.get("_official_credential_id")
        merged = {**bundle, "login_email": email, "login_password": password, "totp_secret": totp_secret}
        if not db.update_official_oauth_tokens(account_id, expected_id, merged):
            raise BrowserAuthError("ChatGPT 凭据已变更，请重试", status_code=503, code="credential_changed")
        db.set_official_reauth_state(account_id, False)
        return db.get_account_secret(account_id) or {}
    finally:
        db.release_official_oauth_refresh(account_id, owner)
