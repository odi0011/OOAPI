"""FastAPI 入口：账户管理、手动执行、设置与静态前端。"""

from __future__ import annotations

import asyncio
import base64
import os
import json as json_lib
import logging
import re
import secrets
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import flash_variant as fv
from . import api_errors, route_checks, notices, test_feed, auth, chat, db, db_maintenance, dot_bridge, gateway_api, gateway_db, gateway_router, login, model_registry, openai_subscription, platform_api, platform_db, pricing, providers, scheduler, service, venv_health, wallet_hub

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# 避免 httpx 将含 state / PKCE verifier 的授权 URL 写入日志
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    notices.init()
    route_checks.init()
    gateway_db.ensure_tables()
    route_checks.restore()
    platform_db.ensure_tables()
    auth.ensure_env_superadmin()
    loop = asyncio.get_running_loop()
    from concurrent.futures import ThreadPoolExecutor
    import anyio
    io_pool = ThreadPoolExecutor(
        max_workers=max(16, int(os.getenv("ODAI_IO_WORKERS", "32"))),
        thread_name_prefix="odai-io",
    )
    loop.set_default_executor(io_pool)
    try:
        anyio.to_thread.current_default_thread_limiter().total_tokens = max(
            40, int(os.getenv("ODAI_ANYIO_THREADS", "64"))
        )
    except Exception:
        pass
    from . import activity as _activity
    _activity.bind_loop(loop)
    test_feed.bind(loop)
    wallet_hub.bind_loop(loop)
    from . import trace_store
    trace_store.start()
    from . import reconciliation
    reconciliation.init()
    dot_task = asyncio.create_task(dot_bridge.worker())
    scheduler.start_scheduler()
    async def jobs():
        receipts = asyncio.create_task(reconciliation.worker())
        try:
            await asyncio.Event().wait()
        finally:
            receipts.cancel()
            await asyncio.gather(receipts, return_exceptions=True)

    async def lead():
        if not os.getenv("ODAI_ROLLING"):
            return await jobs()
        import fcntl
        with (db.DATA_DIR / ".scheduler.lock").open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(1)
            await jobs()

    leader = asyncio.create_task(lead())
    try:
        yield
    finally:
        leader.cancel()
        dot_task.cancel()
        scheduler.stop_scheduler()
        await asyncio.gather(leader, dot_task, return_exceptions=True)
        await asyncio.to_thread(trace_store._jobs.join)
        io_pool.shutdown(wait=False)


def _canonical_origin(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw or raw.lower() == "null":
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _origin_from_url(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or parsed.username is not None or parsed.password is not None:
        return None
    return _canonical_origin(f"{scheme}://{parsed.netloc}")


def _public_base_url_setting(settings: dict[str, Any] | None) -> str:
    if not isinstance(settings, dict):
        return ""
    return str((settings.get("gateway") or {}).get("public_base_url") or "").strip()


def _validate_public_base_url(raw: str) -> str:
    """Validate a configured public_base_url, returning it without trailing slash or ''."""
    value = str(raw or "").strip().rstrip("/")
    if not value:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value):
        return ""
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return ""
    if (parsed.scheme.lower() not in ("http", "https") or not hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or "?" in value or "#" in value):
        return ""
    return value


def _configured_origin_state(settings: dict[str, Any] | None) -> tuple[bool, str | None]:
    """Return (is_configured, origin); invalid non-empty config yields (True, None)."""
    raw = _public_base_url_setting(settings)
    if not raw:
        return False, None
    validated = _validate_public_base_url(raw)
    if not validated:
        return True, None
    return True, _origin_from_url(validated)


def _configured_origin(settings: dict[str, Any] | None) -> str | None:
    _, origin = _configured_origin_state(settings)
    return origin


_ORIGIN_CACHE_TTL_SEC = 30.0
_origin_cache_lock = threading.Lock()
_origin_cache_key: tuple[str, str] | None = None
_origin_cache_state: tuple[bool, str | None] | None = None
_origin_cache_expires = 0.0


def _clear_origin_cache() -> None:
    global _origin_cache_key, _origin_cache_state, _origin_cache_expires
    with _origin_cache_lock:
        _origin_cache_key = None
        _origin_cache_state = None
        _origin_cache_expires = 0.0


def _configured_origin_state_cached() -> tuple[bool, str | None]:
    """Cache the configured origin state (unset vs configured valid/invalid) for a short TTL."""
    global _origin_cache_key, _origin_cache_state, _origin_cache_expires
    key = (str(db.DB_PATH), str(db.DATA_DIR))
    now = time.monotonic()
    with _origin_cache_lock:
        if _origin_cache_key == key and _origin_cache_state is not None and now < _origin_cache_expires:
            return _origin_cache_state
    try:
        state = _configured_origin_state(db.load_settings())
    except Exception:
        state = (True, None)
    with _origin_cache_lock:
        _origin_cache_key = key
        _origin_cache_state = state
        _origin_cache_expires = time.monotonic() + _ORIGIN_CACHE_TTL_SEC
    return state


def _configured_origin_cached() -> str | None:
    _, origin = _configured_origin_state_cached()
    return origin


def _request_origin(request: Request) -> str | None:
    is_configured, configured = _configured_origin_state_cached()
    if is_configured:
        # Non-empty public_base_url is authoritative; invalid values fail closed
        # instead of trusting a request-supplied Host header.
        return configured
    host = str(request.headers.get("host") or "").strip()
    if not host or len(host) > 255:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in host):
        return None
    if any(ch in host for ch in "/\\@?#,"):
        return None
    scheme = "https" if auth.request_is_secure(request) else "http"
    return _canonical_origin(f"{scheme}://{host}")


def _cross_origin(request: Request) -> bool:
    site = str(request.headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return True
    origin = request.headers.get("origin")
    if origin is not None:
        origin_norm = _canonical_origin(origin)
        if origin_norm is None:
            return True
        expected = _request_origin(request)
        return expected is None or origin_norm != expected
    referer = request.headers.get("referer")
    if referer:
        ref_origin = _origin_from_url(referer)
        if ref_origin is None:
            return True
        expected = _request_origin(request)
        return expected is None or ref_origin != expected
    # Non-browser API clients may omit both headers. Browsers send Origin or
    # Sec-Fetch-Site on cross-site state-changing requests; SameSite=Lax is
    # the baseline defense when both are absent.
    return False


def _websocket_origin_allowed(websocket: WebSocket) -> bool:
    origin = _canonical_origin(websocket.headers.get("origin"))
    if origin is None:
        return False
    expected = _request_origin(websocket)
    return expected is not None and origin == expected


app = FastAPI(title="ODAI", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.include_router(notices.router)


_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; media-src 'self' data: blob: https:; "
    "font-src 'self' data:; connect-src 'self' https: wss:; worker-src 'self' blob:; "
    "frame-ancestors 'self'; base-uri 'self'; form-action 'self' https:"
)
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "SAMEORIGIN",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": _CSP,
}
_HSTS = "max-age=31536000; includeSubDomains"

STATIC_CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
STATIC_CACHE_PUBLIC = "public, max-age=86400, stale-while-revalidate=604800"
STATIC_CACHE_HTML = "no-cache"
_HASHED_STATIC_ASSET_RE = re.compile(
    r"^/static/app/assets/(?:.+/)?[^/]+-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$"
)


def _static_cache_control(path: str) -> str | None:
    if not path.startswith("/static/"):
        return None
    if path.lower().endswith(".html"):
        return STATIC_CACHE_HTML
    if _HASHED_STATIC_ASSET_RE.match(path):
        return STATIC_CACHE_IMMUTABLE
    return STATIC_CACHE_PUBLIC


def _apply_static_cache_headers(request: Request, response: Response) -> None:
    if "cache-control" in response.headers:
        return
    if response.status_code not in (200, 304):
        return
    value = _static_cache_control(request.url.path)
    if value:
        response.headers["Cache-Control"] = value


def _apply_security_headers(request: Request, response: Response) -> None:
    for name, value in _SECURITY_HEADERS.items():
        if name not in response.headers:
            response.headers[name] = value
    if auth.request_is_secure(request) and "strict-transport-security" not in response.headers:
        response.headers["Strict-Transport-Security"] = _HSTS


@app.middleware("http")
async def check_console_origin(request: Request, call_next):
    request_id = api_errors.new_request_id()
    request.state.request_id = request_id
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.url.path.startswith("/api/") and _cross_origin(request):
        response = api_errors.error_response(
            request, 403, "请从当前控制台发起操作", code="forbidden"
        )
    else:
        response = await call_next(request)
    # Provider credentials are independent of the panel cookie. Keep the original
    # status in run history and preserve API key / MCP authentication contracts.
    if (response.status_code == 401 and response.headers.get("X-ODAI-Session") != "invalid"
            and (request.url.path == "/api/accounts" or request.url.path.startswith(("/api/accounts/", "/api/login/")))):
        response.status_code = 502
        response.headers["X-ODAI-Upstream-Status"] = "401"
        response.headers["Cache-Control"] = "no-store"
        if "www-authenticate" in response.headers:
            del response.headers["www-authenticate"]
    response.headers.setdefault("X-ODAI-Request-Id", request_id)
    _apply_static_cache_headers(request, response)
    _apply_security_headers(request, response)
    return response


def _release_version() -> str | None:
    for name in ("ODAI_RELEASE_VERSION", "ODAI_VERSION"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value[:128]
    return None


BACKUP_MARKER_NAME = ".last-backup.json"
BACKUP_MARKER_ENV_NAMES = ("ODAI_BACKUP_MARKER", "ODAI_BACKUP_MARKER_PATH")
BACKUP_MAX_AGE_SEC = 36 * 3600


def _backup_marker_path() -> Path:
    for name in BACKUP_MARKER_ENV_NAMES:
        value = (os.getenv(name) or "").strip()
        if value:
            return Path(value)
    return Path(db.DATA_DIR) / BACKUP_MARKER_NAME


def _parse_marker_timestamp(data: dict[str, Any]) -> float | None:
    for key in ("created_at", "timestamp", "backed_up_at", "completed_at", "time"):
        value = data.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            if value > 0:
                return float(value)
            continue
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        try:
            epoch = float(text)
        except ValueError:
            epoch = 0.0
        if epoch > 0:
            return epoch
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
        try:
            parsed = datetime.strptime(text, "%Y%m%d-%H%M%S")
            parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
    return None


def _backup_freshness() -> tuple[bool | None, float | None]:
    try:
        marker_path = _backup_marker_path()
        if not marker_path.is_file() or marker_path.stat().st_size > 1024 * 1024:
            return None, None
        with open(marker_path, "r", encoding="utf-8") as handle:
            data = json_lib.load(handle)
    except (OSError, ValueError, UnicodeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    timestamp = _parse_marker_timestamp(data)
    if timestamp is None:
        return None, None
    age = max(0.0, time.time() - timestamp)
    return age <= BACKUP_MAX_AGE_SEC, round(age, 3)


def _healthz_show_details(request: Request | None) -> bool:
    if request is None:
        return True
    if os.environ.get("ODAI_LOCAL_NGINX") == "1":
        fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if fwd and fwd not in ("127.0.0.1", "::1", "localhost"):
            try:
                user = auth.get_current_user_optional(request)
                if user and user.get("role") == "superadmin":
                    return True
            except Exception:
                pass
            return False
    return True


@app.get("/healthz")
def healthz(request: Request) -> JSONResponse:
    """Coarse health report; redacts detailed operational checks for external unauthenticated requests."""
    probe = db.health_probe()
    db_ok = bool(probe.get("ok"))
    schema_version = int(probe.get("version") or 0)
    schema_ok = (
        db_ok
        and not probe.get("missing_tables")
        and schema_version >= db.SCHEMA_VERSION
    )
    scheduler_state = scheduler.scheduler_status()
    scheduler_age = scheduler_state.get("last_tick_age_sec")
    scheduler_ok = scheduler.scheduler_healthy(status=scheduler_state)
    encryption_ok = db.credential_encryption_enabled()
    backup_ok, backup_age = _backup_freshness()
    try:
        integrity = db_maintenance.integrity_status()
    except Exception:
        integrity = {
            "ok": None,
            "last_check_at": None,
            "failures": [],
            "detail": None,
            "wal_size_bytes": 0,
        }
    try:
        venv = venv_health.health_status()
    except Exception:
        venv = {
            "ok": None,
            "package_count": None,
            "mismatch_count": None,
            "python_version": None,
        }
    checks: dict[str, Any] = {
        "db": {"ok": db_ok},
        "schema": {"ok": bool(schema_ok), "version": schema_version},
        "scheduler": {"ok": bool(scheduler_ok), "last_tick_age_sec": scheduler_age},
        "encryption": {"ok": bool(encryption_ok)},
        "backup": {"ok": backup_ok, "age_sec": backup_age},
        "integrity": integrity,
        "venv": venv,
    }
    if not db_ok:
        checks["db"]["detail"] = "db_unavailable"
    critical_ok = db_ok and schema_ok and scheduler_ok
    if critical_ok:
        status = (
            "ok"
            if encryption_ok
            and backup_ok is not False
            and integrity.get("ok") is not False
            and venv.get("ok") is not False
            else "degraded"
        )
        status_code = 200
    else:
        status = "error"
        status_code = 503
    if not _healthz_show_details(request):
        return JSONResponse({"status": status}, status_code=status_code,
                            headers={"Cache-Control": "no-store"})
    payload: dict[str, Any] = {"status": status, "checks": checks}
    version = _release_version()
    if version:
        payload["version"] = version
    return JSONResponse(payload, status_code=status_code,
                        headers={"Cache-Control": "no-store"})


class AccountCreate(BaseModel):
    app: str
    name: str = Field(min_length=1, max_length=60)
    credential: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    device_id: str | None = None
    extra_headers: dict[str, str] | None = None
    proxy_id: str | None = None
    proxy_mode: str | None = None
    proxy_url: str | None = None
    dots_enabled: bool | None = None
    login_email: str | None = None
    login_password: str | None = None
    totp_secret: str | None = None


class AccountPatch(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    credential: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    device_id: str | None = None
    extra_headers: dict[str, str] | None = None
    enabled_checkin: bool | None = None
    enabled_test: bool | None = None
    rules: dict[str, Any] | None = None
    proxy_id: str | None = None
    proxy_mode: str | None = None
    proxy_url: str | None = None
    dots_enabled: bool | None = None
    login_email: str | None = None
    login_password: str | None = None
    totp_secret: str | None = None


class AccountReject(BaseModel):
    reason: str | None = None




# Account forms accept secrets even when the request is invalid. Pydantic's
# input, context, messages or nested locations can include submitted data.
_ACCOUNT_FORM_SCHEMAS = {
    ("POST", "/api/accounts"): AccountCreate,
    ("PATCH", "/api/accounts/{account_id}"): AccountPatch,
}
_ACCOUNT_FORM_ERRORS = {
    "missing": "Field required",
    "string_type": "Input should be a valid string",
    "string_too_short": "String is too short",
    "string_too_long": "String is too long",
    "dict_type": "Input should be a valid dictionary",
    "bool_type": "Input should be a valid boolean",
    "bool_parsing": "Input should be a valid boolean",
    "int_type": "Input should be a valid integer",
    "int_parsing": "Input should be a valid integer",
    "int_parsing_size": "Input should be a valid integer",
    "int_from_float": "Input should be a valid integer",
    "json_invalid": "Invalid JSON",
    "model_attributes_type": "Input should be a valid object",
    "model_type": "Input should be a valid object",
}


@app.exception_handler(StarletteHTTPException)
async def _api_http_exception(request: Request, exc: StarletteHTTPException):
    return api_errors.error_response(
        request,
        exc.status_code,
        exc.detail,
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def _redact_account_form_validation(request: Request, exc: RequestValidationError):
    route = request.scope.get("route")
    schema = _ACCOUNT_FORM_SCHEMAS.get((request.method, getattr(route, "path", None)))
    if schema is None:
        return api_errors.error_response(
            request,
            422,
            jsonable_encoder(exc.errors()),
            code="validation_error",
        )
    detail = []
    for error in exc.errors():
        code = error.get("type")
        if code not in _ACCOUNT_FORM_ERRORS:
            code = "value_error"
        location = error.get("loc") or ()
        loc = ["body"]
        if len(location) >= 2:
            if location[0] == "body" and isinstance(location[1], str) and location[1] in schema.model_fields:
                loc = ["body", location[1]]
            elif code == "json_invalid" and location[0] == "body" and type(location[1]) is int:
                loc = ["body", location[1]]
            elif schema is AccountPatch and location[:2] == ("path", "account_id"):
                loc = ["path", "account_id"]
        detail.append({"loc": loc, "type": code, "msg": _ACCOUNT_FORM_ERRORS.get(code, "Invalid value")})
    return api_errors.error_response(
        request,
        422,
        detail,
        code="validation_error",
    )


def _require_new_proxy(app_id, proxy_id):
    if providers.APPS.get(app_id, {}).get("region") == "国际" and not db.find_proxy(db.load_settings(), (proxy_id or "").strip()):
        raise _input_error("国际版应用请选择有效代理节点", "proxy_id")


def _relay_input_proxy(app_id, body, previous=None):
    if app_id not in db.RELAY_APPS:
        return None
    route = dict(previous or {})
    _apply_account_proxy(route, body.proxy_mode, body.proxy_url, body.proxy_id)
    try:
        return chat._proxy_for(app_id, route)
    except chat.ChatError as exc:
        raise _input_error(exc.message, "proxy_id") from None


def _apply_account_proxy(
    profile: dict[str, Any],
    proxy_mode: str | None,
    proxy_url: str | None,
    proxy_id: str | None = None,
) -> bool:
    if proxy_id is not None:
        clean_id = str(proxy_id).strip()
        profile.pop("proxy_mode", None)
        profile.pop("proxy_url", None)
        if not clean_id:
            profile.pop("proxy_id", None)
            return True
        if db.find_proxy(db.load_settings(), clean_id) is None:
            raise _input_error("所选代理不存在，请先在「设置 → 代理设置」中添加", "proxy_id")
        profile["proxy_id"] = clean_id
        return True
    if proxy_mode is None and proxy_url is None:
        return False
    mode = (proxy_mode if proxy_mode is not None else str(profile.get("proxy_mode") or "default")).strip().lower()
    if mode not in ("default", "direct", "custom"):
        raise _input_error("代理模式无效（仅支持 default / direct / custom）", "proxy_mode")
    profile.pop("proxy_id", None)
    if mode == "default":
        profile.pop("proxy_mode", None)
        profile.pop("proxy_url", None)
    elif mode == "direct":
        profile["proxy_mode"] = "direct"
        profile.pop("proxy_url", None)
    else:
        raw = proxy_url if proxy_url is not None else str(profile.get("proxy_url") or "")
        lines = [line.strip() for line in str(raw).splitlines() if line.strip()]
        if not lines:
            raise _input_error("选择独立代理时请填写代理地址", "proxy_url")
        for line in lines:
            if not line.startswith(("http://", "https://", "socks5://", "socks5h://", "socks4://")):
                raise _input_error("代理地址需以 http://、https:// 或 socks5:// 开头", "proxy_url")
        profile["proxy_mode"] = "custom"
        profile["proxy_url"] = "\n".join(lines)
    return True


class RelayBindBody(BaseModel):
    key_ids: list[str] | None = None
    active_key_id: str | None = None


class RunAllBody(BaseModel):
    kind: str


class LoginStart(BaseModel):
    app: str
    proxy_id: str | None = None
    account_id: int | None = None
    name: str | None = Field(default=None, max_length=60)
    dots_enabled: bool | None = None


class TraeCallbackBody(BaseModel):
    callback_url: str = Field(min_length=1, max_length=8192)


class RelayLoginBody(BaseModel):
    proxy_id: str | None = None
    app: str
    base_url: str = ""
    username: str = ""
    password: str = ""


class ModelSelectBody(BaseModel):
    model: str = Field(min_length=1, max_length=200)


class ChatBody(BaseModel):
    model: str | None = None
    prompt: str = Field(default="", max_length=4000)
    messages: list[dict[str, Any]] | None = None
    mode: Literal["regular", "compact"] = "regular"
    protocol: Literal["native", "legacy"] | None = None


def _input_error(message: str, field: str | None = None, status: int = 400) -> HTTPException:
    detail = {"message": message, "field": field} if field else message
    return HTTPException(status_code=status, detail=detail)


class AuthCredentials(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=6, max_length=128)


class RegisterBody(AuthCredentials):
    avatar: str = Field(default="", max_length=600_000)
    email: str = Field(default="", max_length=200)
    email_code: str = Field(default="", max_length=16)


class SendCodeBody(BaseModel):
    email: str = Field(min_length=3, max_length=200)


class ProfilePatchBody(BaseModel):
    avatar: str | None = Field(default=None, max_length=600_000)
    username: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=200)
    current_password: str | None = Field(default=None, max_length=128)
    new_password: str | None = Field(default=None, max_length=128)


class SmtpTestBody(BaseModel):
    to_email: str = Field(min_length=3, max_length=200)
    smtp: dict[str, Any] | None = None


class UserPatchBody(BaseModel):
    content_audit: bool | None = None
    role: Literal["superadmin", "viewer"] | None = None
    permissions: list[str] | None = None
    enabled: bool | None = None


class UserBatchBody(BaseModel):
    ids: list[int] = Field(default_factory=list)
    action: str = ""
    role: str | None = None
    permissions: list[str] | None = None


@app.get("/api/auth/me")
def api_auth_me(request: Request) -> dict[str, Any]:
    user = auth.get_current_user_optional(request)
    return {
        "authenticated": user is not None,
        "user": user,
        "has_users": auth.has_users(),
        "permissions_meta": auth.PERMISSION_META,
        "auth_config": auth.public_auth_config(),
    }


@app.post("/api/auth/send-code")
def api_auth_send_code(body: SendCodeBody, request: Request) -> dict[str, Any]:
    auth.limit_attempts(request, 'send-code', body.email)
    try:
        auth.send_register_code(body.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True}


@app.post("/api/auth/register")
def api_auth_register(body: RegisterBody, request: Request, response: Response) -> dict[str, Any]:
    auth.limit_attempts(request, 'register', body.username)
    if body.email_code:
        auth.limit_attempts(request, 'verify-code', body.email or "")
    try:
        user = auth.register_user(
            body.username,
            body.password,
            avatar=body.avatar,
            email=body.email,
            email_code=body.email_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    token = auth.create_session(
        user["id"],
        user_agent=request.headers.get("user-agent"),
        client_ip=auth.request_client_ip(request),
    )
    auth.set_session_cookie(response, token, secure=auth.request_is_secure(request))
    platform_db.log_audit(
        user_id=user["id"], username=user["username"], category="auth", action="register",
        target_type="user", target_id=user["id"], summary=f"新用户 {user['username']} 注册成功",
        ip=gateway_router.extract_client_ip(request.headers, request.client.host if request.client else ""),
    )
    return {"user": user}


@app.patch("/api/auth/profile")
def api_auth_profile(
    body: ProfilePatchBody,
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    if body.new_password:
        auth.limit_attempts(request, "profile-password", str(user["id"]))
    try:
        updated = auth.update_profile(
            user["id"],
            avatar=body.avatar,
            username=body.username,
            email=body.email,
            current_password=body.current_password,
            new_password=body.new_password,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="用户不存在") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    changed = [k for k in ("avatar", "username", "email") if getattr(body, k) is not None]
    if body.new_password:
        changed.append("password")
        auth.set_session_cookie(
            response,
            auth.create_session(
                updated["id"],
                user_agent=request.headers.get("user-agent"),
                client_ip=auth.request_client_ip(request),
            ),
            secure=auth.request_is_secure(request),
        )
    platform_db.log_audit(
        user_id=updated["id"], username=updated["username"], category="mutate", action="profile_update",
        target_type="user", target_id=updated["id"], summary=f"更新个人资料（{', '.join(changed) or '无变更'}）",
        ip=gateway_router.extract_client_ip(request.headers, request.client.host if request.client else ""),
    )
    return {"user": updated}


@app.post("/api/auth/login")
def api_auth_login(body: AuthCredentials, request: Request, response: Response) -> dict[str, Any]:
    auth.limit_attempts(request, 'login', body.username)
    try:
        user = auth.authenticate(body.username, body.password)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from None
    token = auth.create_session(
        user["id"],
        user_agent=request.headers.get("user-agent"),
        client_ip=auth.request_client_ip(request),
    )
    auth.set_session_cookie(response, token, secure=auth.request_is_secure(request))
    platform_db.log_audit(
        user_id=user["id"], username=user["username"], category="auth", action="login",
        target_type="user", target_id=user["id"], summary=f"用户 {user['username']} 登录系统",
        ip=gateway_router.extract_client_ip(request.headers, request.client.host if request.client else ""),
    )
    return {"user": user}


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response) -> dict[str, Any]:
    u = auth.get_current_user_optional(request)
    auth.delete_session(auth.extract_token(request))
    auth.clear_session_cookie(response)
    if u:
        platform_db.log_audit(
            user_id=u["id"], username=u["username"], category="auth", action="logout",
            target_type="user", target_id=u["id"], summary=f"用户 {u['username']} 退出登录",
            ip=gateway_router.extract_client_ip(request.headers, request.client.host if request.client else ""),
        )
    return {"ok": True}


@app.get("/api/auth/sessions")
def api_auth_sessions(
    request: Request,
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    sessions = auth.list_sessions(user["id"], auth.extract_token(request))
    platform_db.log_audit(
        user_id=user["id"], username=user["username"], category="auth", action="session_list",
        target_type="user", target_id=user["id"], summary=f"用户 {user['username']} 查看登录会话（{len(sessions)} 个）",
        ip=gateway_router.extract_client_ip(request.headers, request.client.host if request.client else ""),
    )
    return {"sessions": sessions}


@app.delete("/api/auth/sessions/{session_id}")
def api_auth_session_revoke(
    session_id: str,
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    current_token = auth.extract_token(request)
    if not auth.revoke_session(user["id"], session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    is_current = bool(
        current_token and auth._token_hash(current_token).startswith(session_id.strip().lower())
    )
    if is_current:
        auth.clear_session_cookie(response)
    platform_db.log_audit(
        user_id=user["id"], username=user["username"], category="auth", action="session_revoke",
        target_type="user", target_id=user["id"],
        summary=f"用户 {user['username']} 踢出{'当前' if is_current else '一个'}登录会话",
        ip=gateway_router.extract_client_ip(request.headers, request.client.host if request.client else ""),
    )
    return {"ok": True}


@app.post("/api/auth/sessions/revoke-others")
def api_auth_sessions_revoke_others(
    request: Request,
    user: dict[str, Any] = Depends(auth.get_current_user),
) -> dict[str, Any]:
    revoked = auth.revoke_other_sessions(user["id"], auth.extract_token(request))
    platform_db.log_audit(
        user_id=user["id"], username=user["username"], category="auth", action="session_revoke_others",
        target_type="user", target_id=user["id"],
        summary=f"用户 {user['username']} 踢出其他 {revoked} 个登录会话",
        ip=gateway_router.extract_client_ip(request.headers, request.client.host if request.client else ""),
    )
    return {"revoked": revoked}


@app.post("/api/auth/audit-notice")
def acknowledge_audit(notice_id: int, user: dict = Depends(auth.get_current_user)):
    uid = user['id']
    with db.db() as conn:
        updated = conn.execute("""UPDATE users SET content_audit='active'
            WHERE id=? AND content_audit='pending'
            AND ?=(SELECT MAX(id) FROM notices WHERE recipient=? AND kind='pending')""",(uid,notice_id,uid))
        if not updated.rowcount:
            raise HTTPException(409,'申请状态已更新，请重新查看通知')
        conn.execute("INSERT OR IGNORE INTO notice_reads VALUES(?,?)",(uid,notice_id))
    return {"ok": True}


@app.get("/api/users")
def api_list_users(_user: dict[str, Any] = Depends(auth.require_permission("users:manage"))) -> dict[str, Any]:
    return {
        "users": auth.list_users(include_stats=True),
        "permissions_meta": auth.PERMISSION_META,
        "default_viewer_permissions": list(auth.ROLE_DEFAULT_PERMISSIONS["viewer"]),
        "today": db.today_str(),
    }


def _user_change_fields(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    fields: list[str] = []
    for key in ("role", "permissions", "enabled", "content_audit"):
        if before.get(key) != after.get(key):
            fields.append(key)
    return fields


def _user_change_summary(
    before: dict[str, Any], after: dict[str, Any], fields: list[str]
) -> str:
    parts: list[str] = []
    if "role" in fields:
        parts.append(f"角色 {before.get('role')}→{after.get('role')}")
    if "permissions" in fields:
        old_perms = ",".join(before.get("permissions") or []) or "无"
        new_perms = ",".join(after.get("permissions") or []) or "无"
        parts.append(f"权限 {old_perms}→{new_perms}")
    if "enabled" in fields:
        parts.append(
            f"启用 {'开' if before.get('enabled') else '关'}→{'开' if after.get('enabled') else '关'}"
        )
    if "content_audit" in fields:
        parts.append(
            f"内容审计 {before.get('content_audit') or 'off'}→{after.get('content_audit') or 'off'}"
        )
    return "；".join(parts)


def _log_user_change_audit(
    actor: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    batch: bool = False,
    batch_action: str = "",
) -> list[str]:
    fields = _user_change_fields(before, after)
    if not fields:
        return fields
    summary = _user_change_summary(before, after, fields)
    platform_db.log_audit(
        user_id=actor["id"],
        username=actor["username"],
        category="mutate",
        action="user.batch_update" if batch else "user.update",
        target_type="user",
        target_id=after["id"],
        target_name=after["username"],
        summary=("批量" if batch else "") + f"用户变更 · {after['username']} · {summary}",
        details={
            "target_username": after["username"],
            "batch_action": batch_action,
            "changed_fields": fields,
            "before": {key: before.get(key) for key in fields},
            "after": {key: after.get(key) for key in fields},
        },
    )
    return fields


def _self_protection_error(
    actor: dict[str, Any],
    target_id: int,
    *,
    role: str | None = None,
    enabled: bool | None = None,
) -> str | None:
    if actor["id"] != target_id:
        return None
    if enabled is False:
        return "不能停用当前登录的管理员账号"
    if role is not None and role != "superadmin":
        return "不能降权当前登录的管理员账号"
    return None


@app.post("/api/users/batch")
def api_batch_users(
    body: UserBatchBody,
    _user: dict[str, Any] = Depends(auth.require_permission("users:manage")),
) -> dict[str, Any]:
    if _user["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="仅超级管理员可修改用户权限")
    if not body.ids:
        raise HTTPException(status_code=400, detail="请选择用户")
    if len(body.ids) > 100:
        raise HTTPException(status_code=400, detail="单次批量操作最多 100 个用户")
    action = str(body.action or "").strip().lower()
    if action not in ("enable", "disable", "set_role", "set_permissions"):
        raise HTTPException(status_code=400, detail="不支持的批量操作")

    unique_ids = list(dict.fromkeys(body.ids))
    results: list[dict[str, Any]] = []
    for raw_id in unique_ids:
        code_id = int(raw_id)
        try:
            before = auth.get_user(code_id)
            if not before:
                results.append({"id": code_id, "ok": False, "error": "用户不存在"})
                continue
            if action == "set_role":
                new_role = str(body.role or "").strip()
                if new_role not in auth.VALID_ROLES:
                    results.append({"id": code_id, "ok": False, "error": "无效的角色"})
                    continue
                self_error = _self_protection_error(_user, code_id, role=new_role)
                if self_error:
                    results.append({"id": code_id, "ok": False, "error": self_error})
                    continue
                updated = auth.update_user(code_id, role=new_role)
            elif action == "set_permissions":
                if body.permissions is None or not isinstance(body.permissions, list):
                    results.append({"id": code_id, "ok": False, "error": "缺少权限列表"})
                    continue
                invalid = [
                    key for key in body.permissions if key not in auth.ALL_PERMISSIONS
                ]
                if invalid:
                    results.append(
                        {
                            "id": code_id,
                            "ok": False,
                            "error": "无效的权限：" + ",".join(str(key) for key in invalid[:5]),
                        }
                    )
                    continue
                updated = auth.update_user(code_id, permissions=body.permissions)
            else:
                enabled = action == "enable"
                self_error = _self_protection_error(
                    _user, code_id, enabled=enabled if not enabled else None
                )
                if self_error:
                    results.append({"id": code_id, "ok": False, "error": self_error})
                    continue
                updated = auth.update_user(code_id, enabled=enabled)
            _log_user_change_audit(
                _user, before, updated, batch=True, batch_action=action
            )
            results.append({"id": code_id, "ok": True})
        except KeyError:
            results.append({"id": code_id, "ok": False, "error": "用户不存在"})
        except ValueError as exc:
            results.append({"id": code_id, "ok": False, "error": str(exc)})
        except Exception:
            results.append({"id": code_id, "ok": False, "error": "操作失败"})

    success = sum(1 for item in results if item.get("ok"))
    failed = len(results) - success
    platform_db.log_audit(
        user_id=_user["id"],
        username=_user["username"],
        category="mutate",
        action="user.batch_update",
        target_type="user",
        target_id=f"batch:{action}:{len(results)}",
        summary=f"批量用户操作 {action}：共 {len(results)} 项，成功 {success} 项，失败 {failed} 项",
        details={
            "batch_action": action,
            "total": len(results),
            "success": success,
            "failed": failed,
            "results": results,
        },
    )
    summary = {
        "total": len(results),
        "success": success,
        "succeeded": success,
        "updated": success,
        "failed": failed,
    }
    return {"results": results, "summary": summary, "action": action}


@app.patch("/api/users/{user_id}")
def api_update_user(
    user_id: int,
    body: UserPatchBody,
    _user: dict[str, Any] = Depends(auth.require_permission("users:manage")),
) -> dict[str, Any]:
    if _user["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="仅超级管理员可修改用户权限")
    self_error = _self_protection_error(
        _user, user_id, role=body.role, enabled=body.enabled
    )
    if self_error:
        raise HTTPException(status_code=400, detail=self_error)
    if body.permissions is not None:
        invalid = [key for key in body.permissions if key not in auth.ALL_PERMISSIONS]
        if invalid:
            raise HTTPException(
                status_code=400,
                detail="无效的权限：" + ",".join(str(key) for key in invalid[:5]),
            )
    try:
        before = auth.get_user(user_id)
        if not before:
            raise KeyError("用户不存在")
        audit = None
        if body.content_audit is not None:
            audit = ("active" if _user["id"] == user_id else "pending") if body.content_audit else "off"
        updated = auth.update_user(
            user_id,
            role=body.role,
            permissions=body.permissions,
            enabled=body.enabled,
            content_audit=audit,
        )
        _log_user_change_audit(_user, before, updated)
        if audit is not None:
            platform_db.log_audit(user_id=_user["id"], username=_user["username"], category="mutate",
                action="user.content_audit", target_type="user", target_id=user_id,
                summary=f"内容审计 · {updated['username']} · {audit}")
    except KeyError:
        raise HTTPException(status_code=404, detail="用户不存在") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"user": updated}


CHAT_SUPPORTED_APPS: set[str] = {
    db.OPENAI_APP,
    "workbuddy", "workbuddy_ai", "codebuddy_ai",
    "qoder", "qoder_global",
    "trae", "trae_global",
    "zcode", "zcode_global",
    "minimax_code",
    "codearts",
    "dumate",
    "monkeycode", "monkeycode_global",
    "modelscope",
    *db.RELAY_APPS,
}


def _official_entry_enabled(request: Request | None, user: dict[str, Any] | None = None) -> bool:
    # Use the server-resolved scheme, never parse a client-supplied forwarding header here.
    return bool(request and request.scope.get("scheme") == "https" and db.official_keys_enabled())


def _apps_meta(request: Request | None = None, user: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    apps = [{**providers.APPS[app_id], "chat_supported": app_id in CHAT_SUPPORTED_APPS}
            for app_id in providers.APP_ORDER]
    for meta in apps:
        if meta["id"] == db.OPENAI_APP:
            meta["credential_entry_enabled"] = _official_entry_enabled(request, user)
    return apps


def _visible_account_ids(user: dict[str, Any] | None) -> set[int] | None:
    return db._visible_account_ids(user)


def _status_visible_account_ids(user: dict[str, Any] | None) -> set[int] | None:
    """Active pool accounts visible on /accounts (mirrors /api/overview)."""
    if not user:
        return set()
    if user.get("role") == "superadmin":
        return None
    return set(db.all_account_ids())


def _history_view(data, user):
    if user["role"] == "superadmin":
        return data
    def redact(value):
        if isinstance(value, dict):
            value.pop("account_name", None)
            for child in value.values():
                redact(child)
        elif isinstance(value, list):
            for child in value:
                redact(child)
    redact(data)
    return data


def _redact_chat_content(value):
    if isinstance(value, dict):
        value.pop("prompt", None)
        value.pop("response", None)
        for child in value.values():
            _redact_chat_content(child)
    elif isinstance(value, list):
        for child in value:
            _redact_chat_content(child)


def _mask_account(account, user):
    if user and user["role"] != "superadmin":
        account["name"] = f"账户 #{account['id']}"
        _history_view(account, user)
        _redact_chat_content(account.get("latest_chat"))
        profile = account.get("profile") or {}
        for field in ("email", "nickname", "username", "uid", "name", "user_id",
                      "phone", "mobile", "telephone"):
            profile.pop(field, None)


def _overview(user: dict[str, Any] | None = None, request: Request | None = None) -> dict[str, Any]:
    subset=request.query_params.get("subset") if request and user and user["role"]=="superadmin" else None
    if subset is not None:
        ids=[int(i) for i in subset.split(",") if i.isdecimal() and len(i)<18][:25]
        accounts = db.account_subset(ids)
    else:
        accounts=db.list_accounts(reviewer=bool(user and user["role"]=="superadmin"),applicant=user and user["id"])
    with db.db() as c:
        params = ids if subset is not None else []
        marks = ",".join("?" for _ in params) or "NULL"
        where = f" WHERE aid IN ({marks})" if subset is not None else ""
        hosts = {h["aid"]: h for h in c.execute("SELECT * FROM hosting" + where, params)}
        assignable = db.group_assignable_ids(c, (a["id"] for a in accounts))
    for a in accounts:
        h=hosts.get(a["id"])
        a["group_assignable"] = a["id"] in assignable
        a["shared"]=bool(h and h["shared"])
        a["host_stopped"]=bool(h and (h["stopped"] or h["paused"]))
    if not user or user["role"]!="superadmin":
        accounts=[a for a in accounts if a["group_assignable"] and not a["host_stopped"] and not a["pending"]]
    settings = db.load_settings()
    today = db.today_str()
    usage_today = gateway_db.account_usage_today(today, ids if subset is not None else None)
    usage_totals = gateway_db.account_usage_totals(ids if subset is not None else None)
    failed_today = 0
    can_edit_accounts = bool(user and auth.has_permission(user, "accounts:update"))
    can_manage_settings = bool(user and auth.has_permission(user, "settings:manage"))
    for account in accounts:
        _mask_account(account, user)
        account["daily_usage"] = usage_today.get(account["id"], {})
        account["total_usage"] = usage_totals.get(account["id"], {"calls": 0, "tokens": 0})
        profile = account.get("profile") or {}
        proxy_item = db.find_proxy(settings, profile.get("proxy_id"))
        account["proxy_route"] = db.proxy_label(settings, profile)
        if proxy_item:
            account["proxy"] = {
                "id": proxy_item["id"],
                "region": proxy_item["region"],
                "port": proxy_item.get("port"),
                "note": proxy_item.get("note") or "",
            }
        else:
            account["proxy"] = None
        if not can_edit_accounts:
            profile.pop("proxy_id", None)
        account["next_tasks"] = {
            kind: scheduler._next_slot(db.effective_rule(settings, account, kind), db.now_cn())
            for kind in ("test", "checkin")
        }
        runs_today = [
            run
            for run in (account.get("latest_test"), account.get("latest_checkin"))
            if run and str(run.get("created_at", "")).startswith(today)
        ]
        if not runs_today:
            continue
        latest = max(runs_today, key=lambda r: r["id"])
        if latest.get("status") == "failed":
            failed_today += 1
    sched = scheduler.next_run_info(settings)
    exposed_settings = db.sanitize_settings(settings)
    if not can_manage_settings:
        exposed_settings = {
            "timezone": settings.get("timezone"),
            "model_icons": settings.get("model_icons") or {},
            "client_icons": settings.get("client_icons") or {},
            "chat_prompt": settings.get("chat_prompt") or "",
            "test_description": settings.get("test_description") or "",
            "test_descriptions": settings.get("test_descriptions") or {},
            "auto_test_after_add": False,
        }
        if can_edit_accounts or (user and auth.has_permission(user, "accounts:read")):
            exposed_settings["proxies"] = [
                {k: node.get(k) for k in ("id", "region", "port", "note")} for node in settings.get("proxies", [])
            ]
        if can_edit_accounts or (user and auth.has_permission(user, "accounts:execute")):
            for field in ("image_rule", "chat_prompts", "image_prompts"):
                exposed_settings[field] = settings.get(field)
        if can_edit_accounts:
            for field in ("risk", "app_risk", "checkin_rule", "test_rule", "checkin_enabled", "test_enabled",
                          "checkin_times", "test_times"):
                exposed_settings[field] = settings[field]
    card_groups = {}
    if user:
        with db.db() as conn:
            for gid, name, description, visibility, aid in conn.execute("""
                SELECT g.id, g.name, g.description, g.visibility, m.account_id
                FROM account_groups g JOIN account_group_members m ON m.group_id=g.id
                WHERE ?=1 OR (g.enabled=1 AND m.enabled=1)
                ORDER BY g.id, m.priority DESC, m.weight DESC, m.account_id
            """, (user.get("role") == "superadmin",)):
                group = card_groups.setdefault(gid, {"id":gid, "name":name, "description":description, "visibility":visibility, "ids":[]})
                group["ids"].append(aid)
    return {
        "apps": _apps_meta(request, user),
        "card_groups": list(card_groups.values()),
        "accounts": accounts,
        "settings": exposed_settings,
        "scheduler": {**sched, "alive": scheduler.scheduler_alive()},
        "today": today,
        "summary": {
            "total_accounts": len(accounts),
            "today_checked": sum(1 for a in accounts if a.get("checked_today")),
            "attention_today": failed_today,
        },
    }


@app.get("/api/overview")
def api_overview(request: Request, user: dict[str, Any] = Depends(auth.require_permission("accounts:read"))) -> Response:
    payload = _overview(user, request)
    raw = json_lib.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Response(content=raw, media_type="application/json")


@app.post("/api/accounts/{account_id}/resume-model")
def resume_model(account_id: int, body: dict = Body(...), user=Depends(auth.get_current_user)):
    if user["role"] != "superadmin":
        raise HTTPException(403, "仅超管可取消冷却")
    model, until = body.get("model"), body.get("until")
    if not isinstance(model, str) or not model or type(until) not in (int, float):
        raise HTTPException(400, "请选择冷却中的模型")
    with db.db() as conn:
        changed = conn.execute("""DELETE FROM model_variant_backoff
            WHERE account_id=? AND model=? AND until_ts=? AND until_ts>?""",
            (account_id, model, until, time.time())).rowcount
    if not changed:
        raise HTTPException(409, "冷却状态已变化，请刷新后重试")
    platform_db.log_audit(user_id=user["id"], username=user["username"], category="mutate",
        action="取消模型冷却", target_type="account", target_id=account_id, target_name=model,
        details={"model":model, "until":until})
    return {"ok":True}


def _account_access(account_id: int, user=Depends(auth.get_current_user)):
    if user["role"] != "superadmin":
        with db.db() as conn:
            row = conn.execute("SELECT pending_by FROM accounts WHERE id=?", (account_id,)).fetchone()
            if row and row["pending_by"] is not None:
                raise HTTPException(404, "账户不存在")


@app.get("/api/accounts/{account_id}", dependencies=[Depends(_account_access)])
def api_account_detail(
    account_id: int,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:read")),
) -> dict[str, Any]:
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    _mask_account(account, _user)
    if not auth.has_permission(_user, "accounts:update"):
        account["profile"].pop("proxy_id", None)
    runs = db.list_runs(account_id, 60)
    chats = db.list_chats(account_id, 30)
    if _user["role"] != "superadmin":
        _redact_chat_content(chats)
    return _history_view({"account": account, "runs": runs, "chats": chats}, _user)


_balance_cache: dict[int, tuple[float, dict[str, Any]]] = {}
_balance_inflight: dict[int, tuple[threading.Event, list[Any]]] = {}
_balance_lock = threading.Lock()


@app.get("/api/accounts/{account_id}/balance", dependencies=[Depends(_account_access)])
def api_balance(
    account_id: int,
    refresh: bool = False,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:read")),
) -> dict[str, Any]:
    account = db.get_account_secret(account_id)
    if not account:
        raise HTTPException(status_code=404, detail="账户不存在")
    flight_event: threading.Event | None = None
    flight_slot: list[Any] | None = None
    leader = False
    with _balance_lock:
        cached = _balance_cache.get(account_id)
        if not refresh and cached and time.monotonic() - cached[0] < 300:
            return cached[1]
        if not refresh:
            inflight = _balance_inflight.get(account_id)
            if inflight is not None:
                flight_event, flight_slot = inflight
            else:
                flight_event = threading.Event()
                flight_slot = []
                _balance_inflight[account_id] = (flight_event, flight_slot)
                leader = True
    if not refresh and not leader and flight_event is not None and flight_slot is not None:
        if not flight_event.wait(timeout=30.0) or not flight_slot:
            raise HTTPException(504, "账户余额查询超时，请稍后重试")
        outcome = flight_slot[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
    try:
        proxies = db.resolve_proxies(db.load_settings(), account["app"], account["profile"])
        if not proxies and db.proxy_required(account["app"], account["profile"]):
            raise HTTPException(503, "代理节点不可用，请重新选择")
        values: dict[str, Any] = {}
        warning = ""
        if account["app"] in db.RELAY_APPS and account["credential"].get("api_key"):
            try:
                values = chat.probe_account_key(account_id).get("values") or {}
            except Exception as exc:
                logging.getLogger("signin_panel.balance").warning(
                    "relay balance probe failed account=%s type=%s", account_id, type(exc).__name__
                )
                warning = "余额暂时无法获取，请稍后重试"
        if not values:
            try:
                if account["app"] == db.OPENAI_APP and account["credential"].get("auth_mode") == "chatgpt_oauth":
                    from . import openai_provider
                    # Dashboard polling must never start an interactive OAuth flow.
                    if account["profile"].get("official_reauth_required"):
                        result = {"values": {}, "warning": "等待重新授权", "updated_at": db.now_str()}
                        if leader and flight_slot is not None:
                            flight_slot.append(result)
                        return result
                    proxy = chat._official_proxy(account)
                    try:
                        values = openai_provider.subscription_usage(account["credential"], proxy)
                    except openai_provider.OpenAIError as exc:
                        if exc.status_code != 401:
                            raise
                        warning = "授权待验证"
                else:
                    values = providers.read_balance(account, proxies[0] if proxies else None)
            except providers.ProviderError as exc:
                warning = ("登录已失效，请重新授权" if exc.result in ("AUTH_EXPIRED", "AUTH_REJECTED")
                           else "余额暂时无法获取，请稍后重试")
            except Exception as exc:
                logging.getLogger("signin_panel.balance").warning(
                    "balance probe failed account=%s type=%s", account_id, type(exc).__name__
                )
                warning = "余额暂时无法获取，请稍后重试"
        result = {"values": values, "updated_at": db.now_str()}
        if warning and not any(v is not None for v in values.values()):
            result["warning"] = warning
        if account["app"] in db.RELAY_APPS:
            result["key_multiplier"] = (db.get_account(account_id) or {}).get("key_multiplier")
        if any(v is not None for v in values.values()):
            with _balance_lock:
                _balance_cache[account_id] = (time.monotonic(), result)
        if leader and flight_slot is not None:
            flight_slot.append(result)
        return result
    except BaseException as exc:
        if leader and flight_slot is not None and not flight_slot:
            flight_slot.append(exc)
        raise
    finally:
        if leader and flight_event is not None:
            with _balance_lock:
                if _balance_inflight.get(account_id) == (flight_event, flight_slot):
                    _balance_inflight.pop(account_id, None)
            flight_event.set()


@app.get("/api/accounts/{account_id}/models", dependencies=[Depends(_account_access)])
def api_account_models(
    account_id: int,
    refresh: bool = Query(default=False),
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:read")),
) -> dict[str, Any]:
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    try:
        models = chat.fetch_models_for_account(account_id, force=refresh)
    except chat.ChatError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from None
    profile = account.get("profile") or {}
    selected = profile.get("selected_model") or (models[0]["id"] if models else "")
    if models and not any(item.get("id") == selected for item in models):
        selected = models[0]["id"]
    if account["app"] in db.RELAY_APPS:
        account = db.get_account(account_id) or account
    hidden = []
    if account["app"] == db.OPENAI_APP:
        snapshot = chat.cached_official_catalog(account_id, include_hidden=True)
        if snapshot:
            hidden = [row for row in snapshot[1] if row.get("upstream_hidden")]
    images = []
    if account["app"] == db.OPENAI_APP and profile.get("official_auth_mode") == "chatgpt_oauth":
        from .openai_provider import IMAGE_TEST_MODELS
        images = [{"id": mid, "name": name, "kind": "image"} for mid, name in IMAGE_TEST_MODELS.items()]
        hidden = [row for row in hidden if row["id"] not in IMAGE_TEST_MODELS]
    return {"models": models, "hidden_models": hidden, "image_models": images, "selected": selected, "key_multiplier": account.get("key_multiplier"),
            "key_bound": account.get("key_bound")}


def _dot_base_url(request: Request) -> str:
    settings = db.load_settings()
    raw = _public_base_url_setting(settings)
    if raw:
        # Keep path-prefix semantics for a valid configured base URL; fail
        # closed (empty base) instead of emitting an invalid URL.
        return _validate_public_base_url(raw)
    return str(request.base_url).rstrip("/")


def _dot_connection_payload(request: Request, account_id: int) -> dict[str, Any]:
    token = dot_bridge.connection_token(account_id)
    return {
        "enabled": True,
        "model": dot_bridge.MODEL,
        "queue": dot_bridge.QUEUE,
        "mcp_url": _dot_base_url(request) + "/dot/mcp/" + token,
        "instructions": dot_bridge.DOT_INSTRUCTIONS,
        **dot_bridge.status(account_id),
    }


def _dot_http_error(exc: dot_bridge.DotError) -> HTTPException:
    status = exc.status_code if 400 <= exc.status_code <= 599 else 503
    return HTTPException(status_code=status, detail=exc.message)


@app.get("/api/accounts/{account_id}/dot", dependencies=[Depends(_account_access)])
def api_account_dot(
    account_id: int,
    request: Request,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:update")),
) -> Response:
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(404, "账户不存在")
    if account["app"] != db.OPENAI_APP:
        raise HTTPException(400, "仅 OpenAI 账户支持 Dot 模型")
    if not dot_bridge.is_enabled(account_id):
        return JSONResponse({"enabled": False, "model": dot_bridge.MODEL},
                            headers={"Cache-Control": "no-store, private"})
    if not _official_entry_enabled(request, _user):
        raise HTTPException(403, "请通过可信 HTTPS 管理入口查看 Dot 接入信息")
    try:
        payload = _dot_connection_payload(request, account_id)
    except dot_bridge.DotError as exc:
        raise _dot_http_error(exc) from None
    return JSONResponse(payload, headers={"Cache-Control": "no-store, private"})


@app.post("/api/accounts/{account_id}/dot/rotate", dependencies=[Depends(_account_access)])
def api_rotate_account_dot(
    account_id: int,
    request: Request,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:update")),
) -> Response:
    account = db.get_account(account_id)
    if account is None:
        raise HTTPException(404, "账户不存在")
    if account["app"] != db.OPENAI_APP:
        raise HTTPException(400, "仅 OpenAI 账户支持 Dot 模型")
    if not dot_bridge.is_enabled(account_id):
        raise HTTPException(400, "请先启用该账户的 Dot 模型")
    if not _official_entry_enabled(request, _user):
        raise HTTPException(403, "请通过可信 HTTPS 管理入口管理 Dot 接入地址")
    try:
        dot_bridge.rotate(account_id)
        chat.invalidate_models(account_id)
        payload = _dot_connection_payload(request, account_id)
    except dot_bridge.DotError as exc:
        raise _dot_http_error(exc) from None
    return JSONResponse(payload, headers={"Cache-Control": "no-store, private"})


async def _dot_mcp_response(request: Request, capability_token: str | None = None) -> Response:
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if request.headers.get("origin"):
        return JSONResponse(
            {"error": {"code": "origin_rejected", "message": "Origin not allowed"}},
            status_code=403, headers=headers,
        )
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return JSONResponse(
            {"error": {"code": "unsupported_media_type", "message": "Content-Type must be application/json"}},
            status_code=415, headers=headers,
        )
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > dot_bridge.MAX_REQUEST_BYTES:
        return JSONResponse(
            {"error": {"code": "request_too_large", "message": "Request too large"}},
            status_code=413, headers=headers,
        )
    raw = await request.body()
    if len(raw) > dot_bridge.MAX_REQUEST_BYTES:
        return JSONResponse(
            {"error": {"code": "request_too_large", "message": "Request too large"}},
            status_code=413, headers=headers,
        )
    token = capability_token
    if token is None:
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        else:
            token = request.headers.get("x-api-key", "").strip()
    if not token:
        return JSONResponse(
            {"error": {"code": "unauthorized", "message": "Authentication required"}},
            status_code=401, headers={**headers, "WWW-Authenticate": "Bearer"},
        )
    try:
        account_id = await asyncio.to_thread(dot_bridge.authenticate, token)
    except dot_bridge.DotError as exc:
        status = exc.status_code if 400 <= exc.status_code <= 599 else 503
        extra = {**headers, **({"WWW-Authenticate": "Bearer"} if status == 401 else {})}
        message = "Authentication required" if status == 401 else exc.message
        return JSONResponse({"error": {"code": exc.code, "message": message}}, status_code=status, headers=extra)
    try:
        status, response = await asyncio.to_thread(dot_bridge.handle_mcp_raw, account_id, raw)
    except dot_bridge.DotError as exc:
        status = exc.status_code if 400 <= exc.status_code <= 599 else 503
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=status, headers=headers)
    if response is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(response, status_code=status, headers=headers)


@app.post("/dot/mcp")
async def dot_mcp_bearer(request: Request) -> Response:
    return await _dot_mcp_response(request)


@app.post("/dot/mcp/{token}")
async def dot_mcp_capability(token: str, request: Request) -> Response:
    return await _dot_mcp_response(request, token)


@app.post("/api/accounts/{account_id}/model", dependencies=[Depends(_account_access)])
def api_account_select_model(
    account_id: int,
    body: ModelSelectBody,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:update")),
) -> dict[str, Any]:
    existing = db.get_account_secret(account_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    profile = dict(existing.get("profile") or {})
    profile["selected_model"] = body.model.strip()
    db.update_account(account_id, profile=profile)
    return {"account": db.get_account(account_id)}


@app.get("/api/test-images/{account_id}/{run_id}")
def test_image_preview(account_id: int, run_id: int,
                       _user=Depends(auth.require_permission("accounts:read"))):
    path = db.test_image_path(account_id, run_id)
    with db.db() as conn:
        visible = conn.execute(
            "SELECT 1 FROM accounts WHERE id=? AND pending_by IS NULL AND ? IN "
            "(SELECT id FROM runs WHERE account_id=? AND kind IN ('chat','image') ORDER BY id DESC LIMIT 60)",
            (account_id, run_id, account_id)).fetchone()
    if not visible:
        raise HTTPException(404)
    # Never follow a symlink out of the managed preview directory.
    try:
        root = (Path(db.DATA_DIR) / "test-images").resolve(strict=True)
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
        if path.is_symlink() or not resolved.is_file():
            raise HTTPException(404)
        data = resolved.read_bytes()
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(404) from None
    return Response(data, media_type="image/png",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


class ImageProbe(BaseModel):
    size: Literal["1024x1024", "1536x1024", "1024x1536"] = "1024x1024"
    quality: Literal["low", "medium", "high"] = "low"
    model: str
    prompt: str = Field(min_length=1, max_length=1000)


_MAX_IMAGE_BYTES = 28 * 1024 * 1024
_MAX_IMAGE_BASE64_CHARS = 40 * 1024 * 1024


def _decode_png_image(encoded: Any) -> bytes:
    """Validate provider image bytes before storing or returning them."""
    try:
        if not isinstance(encoded, str) or not encoded or len(encoded) > _MAX_IMAGE_BASE64_CHARS:
            raise ValueError
        raw = base64.b64decode(encoded, validate=True)
        if (len(raw) > _MAX_IMAGE_BYTES
                or not raw.startswith(b"\x89PNG\r\n\x1a\n")
                or not raw.endswith(b"IEND\xaeB\x60\x82")):
            raise ValueError
        return raw
    except Exception:
        raise ValueError("上游未返回有效的 PNG 图片") from None


@app.post("/api/accounts/{account_id}/images/generations", dependencies=[Depends(_account_access)])
def api_image_probe(account_id: int, body: ImageProbe,
                    _user=Depends(auth.require_permission("accounts:execute"))):
    return _run_image_probe(account_id, body, trigger="manual")


def _run_image_probe(account_id, body, *, trigger):
    from . import openai_provider as provider
    account = db.get_account_secret(account_id)
    if not account:
        raise HTTPException(404, "账户不存在")
    if trigger == "schedule" and (not db.can_run_scheduled(account_id) or not db.image_rule((account.get("rules") or {}).get("image") or db.load_settings().get("image_rule"))["enabled"]):
        return
    if (account["app"] != db.OPENAI_APP or account["credential"].get("auth_mode") != "chatgpt_oauth"
            or body.model not in provider.IMAGE_TEST_MODELS or not body.prompt.strip()):
        raise HTTPException(400, "生图账户、模型或提示词无效")
    if (db.get_cooldown(account_id) or {}).get("until_ts", 0) > time.time() or body.model in db.active_model_holds(account_id):
        raise HTTPException(429, "账户或模型冷却中")
    start = time.monotonic()
    profile = account.get("profile") or {}
    plan_type = str(
        profile.get("plan_type") or (account.get("credential") or {}).get("plan_type") or ""
    ).strip().lower()
    free_web = plan_type == "free"
    details = {
        "model": body.model, "mode": "image",
        "endpoint": ("/backend-api/f/conversation" if free_web else
                     "/backend-api/codex/responses" if body.model == "gpt-image-1" else
                     "/backend-api/codex/images/generations"),
    }
    png_bytes = None
    encoded = ""
    try:
        if not chat._official_proxy(account):
            raise provider.OpenAIError("请先绑定代理节点", 503)
        fresh = chat.ensure_official_credential(account_id)
        proxy = chat._official_proxy(fresh)
        for attempt in range(2):
            plan_type = str(
                (fresh.get("profile") or {}).get("plan_type")
                or (fresh.get("credential") or {}).get("plan_type") or plan_type
            ).strip().lower()
            try:
                if not proxy:
                    raise provider.OpenAIError("代理节点不可用", 503)
                encoded = provider.generate_test_image(
                    fresh["credential"], body.prompt.strip(), proxy,
                    model=body.model, diagnostics=details, plan_type=plan_type, size=body.size, quality=body.quality,
                )
                try:
                    png_bytes = _decode_png_image(encoded)
                except ValueError:
                    raise provider.OpenAIError("上游未返回有效的 PNG 图片", 502) from None
                break
            except provider.OpenAIError as exc:
                if attempt == 0 and exc.status_code == 401:
                    fresh = chat.recover_official_credential(
                        account_id, getattr(exc, "upstream_code", ""), proxy=proxy
                    )
                    proxy = chat._official_proxy(fresh)
                    continue
                raise
    except (provider.OpenAIError, chat.ChatError) as exc:
        db.cool_on_error(account_id, body.model, exc)
        code = getattr(exc, "status_code", None) or getattr(exc, "details", {}).get("status_code", 502)
        db.insert_run(account_id, "image", trigger, "failed", "IMAGE_ERROR", str(exc),
                      dict(details, status_code=code), int((time.monotonic()-start)*1000))
        raise HTTPException(code, str(exc)) from None
    with _balance_lock:
        _balance_cache.pop(account_id, None)
    from . import pricing, platform_db
    details["image_quote"] = {"mode":"test","amount_od":0}
    if png_bytes is None:
        raise HTTPException(502, "上游未返回有效的 PNG 图片")
    db.insert_run(account_id, "image", trigger, "success", "OK", "已生成图片",
                  details, int((time.monotonic()-start)*1000), image_png=png_bytes)
    if trigger == "schedule": return
    return JSONResponse({"b64_json": encoded, "quote": details["image_quote"]}, headers={"Cache-Control": "no-store"})


def _chat_sse(account_id: int, body: ChatBody):
    secret = db.get_account_secret(account_id)
    if secret is None:
        yield "data: " + json_lib.dumps({"type": "error", "message": "账户不存在"}, ensure_ascii=False) + "\n\n"
        return
    app_id = secret["app"]
    compact = body.mode == "compact"
    relay_compact = compact and app_id in db.RELAY_APPS
    gateway_compact = compact and app_id not in db.RELAY_APPS
    profile = secret.get("profile") or {}
    prompt = (body.prompt or "").strip()
    messages = body.messages
    if messages:
        cleaned = []
        for item in messages:
            if isinstance(item, dict) and str(item.get("role") or "") in ("system", "user", "assistant"):
                cleaned.append({"role": str(item["role"]), "content": str(item.get("content") or "")})
        messages = cleaned or None
    if not messages:
        if not prompt:
            prompt = secret["rules"].get("test", {}).get("prompt") or db.pick_prompt(db.load_settings(), "chat")
        messages = [{"role": "user", "content": prompt}]
    elif not prompt:
        for item in reversed(messages):
            if item.get("role") == "user":
                prompt = str(item.get("content") or "")
                break
    model = (body.model or "").strip() or str(profile.get("selected_model") or "")
    try:
        holds = db.active_model_holds(account_id)
        if not model:
            models = chat.fetch_models_for_account(account_id)
            model = next((m["id"] for m in models if m["id"] not in holds), None)
            if not model:
                raise chat.ChatError("该账户没有可用模型")
        if app_id == db.OPENAI_APP and model.lower().startswith("gpt-image-"):
            raise chat.ChatError("请使用独立的生图测试入口")
        if model in holds:
            raise chat.ChatError("该模型正在冷却", result="COOLDOWN")
        if relay_compact:
            endpoint = chat.compact_endpoint(app_id, body.protocol)
        elif gateway_compact:
            endpoint = "/v1/responses/compact (网关智能压缩)"
        elif app_id == db.OPENAI_APP and secret["credential"].get("auth_mode") == "chatgpt_oauth":
            endpoint = "/backend-api/codex/responses"
        elif app_id in db.RELAY_APPS or app_id == db.OPENAI_APP:
            endpoint = "/v1/chat/completions"
        elif app_id in ("qoder", "qoder_global"):
            endpoint = "/algo/api/v2/service/pro/sse/agent_chat_generation"
        elif app_id in ("trae", "trae_global"):
            endpoint = "/api/ide/v1/llm_raw_chat"
        else:
            endpoint = "/v2/chat/completions"
        yield "data: " + json_lib.dumps(
            {"type": "start", "model": model, "prompt": prompt, "endpoint": endpoint, "mode": body.mode}, ensure_ascii=False
        ) + "\n\n"
        response_text = ""
        usage: dict[str, Any] = {}
        started = time.monotonic()
        requests = 0
        error = ""
        failure = 'ERROR'
        error_details = {}
        try:
            if relay_compact:
                events = chat.compact_probe(account_id, model, prompt, body.protocol)
            elif gateway_compact:
                from . import gateway_protocols as _gp
                compact_msgs = [
                    {"role": "system", "content": _gp.COMPACT_SYSTEM_PROMPT},
                    {"role": "user", "content": f"请高保真压缩以下上下文，输出精简要点：\n\n{prompt}"},
                ]
                events = chat.chat_stream_for_account_messages(account_id, model, compact_msgs)
            else:
                events = chat.chat_stream_for_account_messages(account_id, model, messages)
            for event in events:
                if event["type"] == "request":
                    requests += 1
                    continue
                if event["type"] == "usage":
                    usage = event
                    continue
                if event["type"] == "delta":
                    response_text += str(event.get("text") or "")
                yield "data: " + json_lib.dumps(event, ensure_ascii=False) + "\n\n"
            response_text = response_text.strip()
            if not response_text:
                raise chat.ChatError("模型未返回内容")
        except chat.ChatError as exc:
            db.cool_on_error(account_id, model, exc)
            error = exc.message
            failure, error_details = exc.result, exc.details
        except Exception as exc:
            logging.getLogger("signin_panel.chat").warning(
                "chat failed type=%s", type(exc).__name__
            )
            error = f"模型测试失败（{type(exc).__name__}）"
        duration_ms = int((time.monotonic() - started) * 1000)
        status = "failed" if error else "success"
        if failure in ('BUSY', 'COOLDOWN'):
            status = 'info'
        tokens = usage.get("tokens") if type(usage.get("tokens")) is int else 0
        credits = usage.get("credits") if type(usage.get("credits")) in (int, float) else None
        metrics = {"requests": requests, "latency_ms": duration_ms}
        if tokens:
            metrics["tokens"] = tokens
        if credits is not None:
            metrics["credits"] = credits
        details = {**error_details, "model": model, "mode": body.mode, "endpoint": endpoint, "prompt": prompt,
                   "response": response_text, "description": prompt[:200], "error": error, "metrics": metrics}
        kind = "compact" if compact else "chat" if requests or db.auth_failure(failure, error, error_details) else "test"
        if kind == "chat":
            result = db.insert_chat(account_id, model, prompt, response_text, status, error, duration_ms, tokens, credits)
            details["chat_id"] = result["id"]
            if not error and profile.get("selected_model") != model:
                profile["selected_model"] = model
                db.update_account(account_id, profile=profile)
        else:
            result = {"model": model, "prompt": prompt, "response": response_text, "status": status,
                      "error": error, "duration_ms": duration_ms, "tokens": tokens, "credits": credits}
        run = db.insert_run(account_id, kind, "manual", status, failure if error else "OK",
                            error or response_text, details, duration_ms)
        yield "data: " + json_lib.dumps({"type": "error" if error else "done", "message": error,
                                         "chat": result, "run": run}, ensure_ascii=False) + "\n\n"
    except chat.ChatError as exc:
        yield "data: " + json_lib.dumps({"type": "error", "message": exc.message}, ensure_ascii=False) + "\n\n"


@app.post("/api/accounts/{account_id}/chat/stream", dependencies=[Depends(_account_access)])
def api_account_chat_stream(
    account_id: int,
    body: ChatBody,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:execute")),
):
    if db.get_account(account_id) is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    return StreamingResponse(
        _chat_sse(account_id, body),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


async def _submission_user(request: Request, user=Depends(auth.require_permission("accounts:read"))):
    owner = request.path_params.get("login_id")
    if owner:
        session = login._SESSIONS.get(owner)
        if not session or session.get("owner") != user["id"]:
            raise HTTPException(404, "登录会话不存在")
    viewer = user["role"] != "superadmin"
    if viewer and not owner:
        if request.headers.get("x-hosting-consent") != "1":
            raise HTTPException(403, "请先确认托管授权")
        body = await request.json()
        with db.db() as c:
            sharing.validate(c, user["id"], body.get("app"))
    token = login.applicant.set(user if viewer else None)
    scope = login.login_owner.set(user["id"])
    try:
        yield user
    finally:
        login.login_owner.reset(scope)
        login.applicant.reset(token)


@app.post("/api/accounts/{account_id}/reject")
def reject_account(
    account_id: int,
    body: AccountReject | None = Body(default=None),
    user=Depends(auth.get_current_user),
):
    if user["role"] != "superadmin":
        raise HTTPException(403,"仅超管可审核")
    reason = ((body.reason if body is not None and body.reason is not None else "").strip()[:500]) or "已驳回"
    if not db.review_account(account_id,user,False,reason):
        raise HTTPException(409,"申请已处理")
    chat.invalidate_models(account_id)
    with _balance_lock:
        _balance_cache.pop(account_id,None)
    return {"ok":True}


@app.post("/api/accounts/{account_id}/approve")
def approve_account(account_id: int, user=Depends(auth.get_current_user)):
    if user["role"] != "superadmin":
        raise HTTPException(403,"仅超管可审核")
    account = db.get_account(account_id)
    if not account or not account["pending"]:
        raise HTTPException(409,"申请已处理")
    _require_new_proxy(account["app"],account["profile"].get("proxy_id"))
    if not db.review_account(account_id,user,True):
        raise HTTPException(409,"申请已处理")
    return {"ok": True}


def _official_account_input(
    body: AccountCreate | AccountPatch,
    user: dict[str, Any],
    *,
    allow_credential: bool = False,
) -> None:
    for field in ("base_url", "device_id", "extra_headers", "proxy_mode", "proxy_url"):
        if getattr(body, field, None) is not None:
            raise _input_error("官方 OpenAI 接入地址固定且不可覆盖请求参数", field)
    if not allow_credential and getattr(body, "credential", None) is not None:
        raise _input_error("官方 OpenAI 接入请使用对应的凭据表单", "credential")


def _official_secret(request: Request, user: dict[str, Any], raw: str | None) -> dict[str, str]:
    if not _official_entry_enabled(request, user):
        raise HTTPException(403, "请先配置可信 HTTPS 管理入口并启用官方 Key 保险库")
    key = (raw or "").strip()
    if (not key.startswith("sk-") or key.startswith("sk-admin-") or len(key) <= 3 or len(key) > 2048
            or not key.isascii() or not all(ch.isalnum() or ch in "-_" for ch in key)):
        raise _input_error("请输入有效格式的项目 API Key，而非管理密钥或订阅凭据", "api_key")
    return {"api_key": key, "base_url": db.OPENAI_API_BASE}


def _explicit_login_fields(body: AccountCreate | AccountPatch) -> dict[str, str | None]:
    return {
        key: getattr(body, key)
        for key in ("login_email", "login_password", "totp_secret")
        if getattr(body, key, None) is not None
    }


def _validated_login_fields(fields: dict[str, Any]) -> dict[str, str]:
    try:
        return openai_subscription.validate_login_fields(fields)
    except openai_subscription.SubscriptionError as exc:
        raise _input_error(exc.message, "credential") from None


def _official_subscription_secret(
    request: Request, user: dict[str, Any], raw: str, proxy_id: str | None
) -> tuple[dict[str, Any], dict[str, Any], str]:
    if not _official_entry_enabled(request, user):
        raise HTTPException(403, "请先配置可信 HTTPS 管理入口并启用官方 Key 保险库")
    clean_proxy = str(proxy_id or "").strip()
    proxy_url = None
    if clean_proxy:
        item = db.find_proxy(db.load_settings(), clean_proxy)
        if not item or not item.get("enabled", True) or not item.get("url"):
            raise _input_error("所选代理不存在，请先在「设置 → 代理设置」中添加", "proxy_id")
        proxy_url = str(item["url"])
    try:
        credential, profile = openai_subscription.import_credential(raw, proxy=proxy_url)
    except openai_subscription.SubscriptionError as exc:
        status = 400 if exc.status_code in (400, 401, 403) else exc.status_code
        raise _input_error(exc.message, exc.field or "credential", status) from None
    return credential, profile, clean_proxy


@app.post("/api/accounts")
def api_create_account(
    body: AccountCreate,
    request: Request,
    _user: dict[str, Any] = Depends(_submission_user),
) -> dict[str, Any]:
    if (body.proxy_url or body.proxy_mode == 'custom') and not auth.has_permission(_user, 'settings:manage'):
        raise _input_error("请选择已配置的代理节点", "proxy_id")
    app_id = body.app.strip()
    _require_new_proxy(app_id, body.proxy_id)
    if app_id not in providers.APPS:
        raise HTTPException(status_code=400, detail="不支持的应用")
    if app_id != db.OPENAI_APP and body.dots_enabled is not None:
        raise _input_error("仅 OpenAI 账户支持 Dot 模型", "dots_enabled")
    name = body.name.strip()
    if not name:
        raise _input_error("账户名称不能为空", "name")
    if len(name) > 60:
        raise HTTPException(status_code=400, detail="账户名称最多 60 个字符")
    relay = app_id in db.RELAY_APPS
    raw_key = (body.api_key or "").strip()
    key_only = relay and (body.api_key is not None or not body.credential)
    if app_id == db.OPENAI_APP:
        if not _official_entry_enabled(request, _user):
            raise HTTPException(403, "请先配置可信 HTTPS 管理入口并启用官方 Key 保险库")
        _official_account_input(body, _user, allow_credential=True)
        if raw_key and body.credential and body.credential.strip():
            raise _input_error("请选择一种 OpenAI 凭据，不要同时提交项目 Key 和订阅凭据", "credential")
        if raw_key:
            if body.dots_enabled:
                raise _input_error("Dot 仅支持 ChatGPT 订阅", "dots_enabled")
            if _explicit_login_fields(body):
                raise _input_error("项目 API Key 账户不支持配置 ChatGPT 自动登录凭据", "login_email")
            credential = _official_secret(request, _user, raw_key)
            profile = {"base_url": db.OPENAI_API_BASE}
        elif body.credential and body.credential.strip():
            credential, profile, clean_proxy = _official_subscription_secret(
                request, _user, body.credential, body.proxy_id
            )
            login_fields = _explicit_login_fields(body)
            if login_fields:
                credential = {**credential, **_validated_login_fields(login_fields)}
            if clean_proxy:
                profile["proxy_id"] = clean_proxy
        else:
            raise _input_error("请输入项目 API Key，或粘贴 ChatGPT 订阅凭据", "api_key")
    elif _explicit_login_fields(body):
        raise _input_error("仅 OpenAI 订阅账户支持配置自动登录凭据", "login_email")
    elif key_only:
        try:
            route = {}
            _apply_account_proxy(route, body.proxy_mode, body.proxy_url, body.proxy_id)
            validated = chat.validate_relay_key(app_id, body.base_url or "", raw_key, body.extra_headers, proxy_profile=route)
        except chat.ChatError as exc:
            raise _input_error(exc.message, exc.field) from None
        credential = validated["credential"]
        profile = validated["profile"]
    else:
        if not body.credential or not body.credential.strip():
            raise HTTPException(status_code=400, detail="请填写 API Key 或凭据")
        try:
            credential, profile = providers.parse_credential(
                app_id,
                body.credential,
                relay_proxy=_relay_input_proxy(app_id, body),
                device_id=body.device_id,
                extra_headers=body.extra_headers,
            )
        except ValueError as exc:
            raise _input_error(str(exc), "credential") from None
    _apply_account_proxy(profile, body.proxy_mode, body.proxy_url, body.proxy_id)
    try:
        account_id = db.create_account(app_id, name, credential, profile, applicant=login.applicant.get())
    except sqlite3.IntegrityError:
        raise _input_error("该应用下已存在同名账户", "name") from None
    if key_only:
        db.update_account(account_id, enabled_checkin=False)
        chat.invalidate_models(account_id)
    if app_id == db.OPENAI_APP and body.dots_enabled:
        try:
            dot_bridge.set_enabled(account_id, True)
        except dot_bridge.DotError as exc:
            db.delete_account(account_id)
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    return {"account": db.get_account(account_id)}


@app.patch("/api/accounts/{account_id}", dependencies=[Depends(_account_access)])
def api_update_account(
    account_id: int,
    body: AccountPatch,
    request: Request,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:update")),
) -> dict[str, Any]:
    if (body.proxy_url or body.proxy_mode == 'custom') and not auth.has_permission(_user, 'settings:manage'):
        raise _input_error("请选择已配置的代理节点", "proxy_id")
    existing = db.get_account_secret(account_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    name = None
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="账户名称不能为空")
        if len(name) > 60:
            raise HTTPException(status_code=400, detail="账户名称最多 60 个字符")
    credential = None
    profile = None
    old_credential = existing.get("credential") or {}
    old_profile = existing.get("profile") or {}
    app_id = existing["app"]
    dots_change: bool | None = None
    login_update: dict[str, str] | None = None
    if app_id != db.OPENAI_APP and _explicit_login_fields(body):
        raise _input_error("仅 OpenAI 订阅账户支持配置自动登录凭据", "login_email")
    if body.dots_enabled is not None:
        if app_id != db.OPENAI_APP:
            raise _input_error("仅 OpenAI 账户支持 Dot 模型", "dots_enabled")
        old_dots = bool(old_profile.get("dots_enabled"))
        if bool(body.dots_enabled) != old_dots:
            if not _official_entry_enabled(request, _user):
                raise HTTPException(403, "请通过可信 HTTPS 管理入口配置 Dot 模型")
            dots_change = bool(body.dots_enabled)
    if app_id == db.OPENAI_APP:
        old_is_oauth = (old_credential.get("auth_mode") == "chatgpt_oauth"
                        or old_profile.get("official_auth_mode") == "chatgpt_oauth")
        if body.dots_enabled and not old_is_oauth:
            raise _input_error("Dot 仅支持 ChatGPT 订阅", "dots_enabled")
        _official_account_input(body, _user, allow_credential=old_is_oauth)
        explicit_login = _explicit_login_fields(body)
        if ((body.api_key and body.api_key.strip()) or (body.credential and body.credential.strip())
                or body.proxy_id is not None or explicit_login):
            if not _official_entry_enabled(request, _user):
                raise HTTPException(403, "请先配置可信 HTTPS 管理入口并启用官方 Key 保险库")
        if body.enabled_checkin or (body.rules or {}).get("checkin"):
            raise _input_error("OpenAI 不支持签到", "rules")
        if body.api_key and body.api_key.strip():
            if old_is_oauth:
                raise _input_error("该账户为 ChatGPT 订阅账户，请重新授权或导入订阅凭据", "api_key")
            if body.credential and body.credential.strip():
                raise _input_error("请选择一种 OpenAI 凭据，不要同时提交项目 Key 和订阅凭据", "credential")
            if explicit_login:
                raise _input_error("项目 API Key 账户不支持配置 ChatGPT 自动登录凭据", "login_email")
            credential = _official_secret(request, _user, body.api_key)
            profile = {"base_url": db.OPENAI_API_BASE}
        elif body.credential and body.credential.strip():
            if not old_is_oauth:
                raise _input_error("项目 API Key 账户不能直接切换为订阅凭据，请新建订阅账户", "credential")
            credential, new_profile, _clean_proxy = _official_subscription_secret(
                request, _user, body.credential, body.proxy_id if body.proxy_id is not None else old_profile.get("proxy_id")
            )
            profile = {**old_profile, **new_profile}
            if explicit_login:
                credential = {**credential, **_validated_login_fields(explicit_login)}
        elif explicit_login:
            if not old_is_oauth:
                raise _input_error("仅 ChatGPT 订阅账户支持配置自动登录凭据", "login_email")
            login_update = _validated_login_fields(explicit_login)
    elif body.credential is not None and body.credential.strip():
        try:
            credential, profile = providers.parse_credential(
                app_id,
                body.credential,
                relay_proxy=_relay_input_proxy(app_id, body, old_profile),
                device_id=body.device_id,
                extra_headers=body.extra_headers,
            )
        except ValueError as exc:
            raise _input_error(str(exc), "credential") from None

        # 更新凭据时保留未重新填写的设备号、版本和自定义请求头
        old_headers = old_credential.get("headers") or {}
        new_headers = credential.get("headers") or {}
        if old_headers and old_credential.get('base_url') == credential.get('base_url'):
            credential["headers"] = {**old_headers, **new_headers}
        if app_id == "trae":
            if not credential.get("device_id") and old_credential.get("device_id"):
                credential["device_id"] = old_credential["device_id"]
            if not credential.get("app_version") and old_credential.get("app_version"):
                credential["app_version"] = old_credential["app_version"]
            device = credential.get("device_id")
            if device:
                tail = device[-4:] if len(device) >= 4 else device
                profile["device_hint"] = "••••" + tail
                profile["device_configured"] = True
        if app_id == "qoder" and not body.credential.lstrip().startswith("{"):
            old_base = old_credential.get("base_url")
            if old_base and old_base != "https://openapi.qoder.com.cn":
                credential["base_url"] = old_base
                profile["base_url"] = old_base
    elif app_id in db.RELAY_APPS:
        raw_key = (body.api_key or "").strip()
        candidate_base: str | None = None
        if body.base_url is not None:
            try:
                candidate_base = providers._parse_relay_base(
                    {"base_url": body.base_url.strip()}, _relay_input_proxy(app_id, body, old_profile)
                )
            except ValueError as exc:
                raise _input_error(str(exc), "base_url") from None
        old_base = str(old_credential.get("base_url") or old_profile.get("base_url") or "").rstrip("/")
        base_changed = candidate_base is not None and candidate_base != old_base
        if raw_key or base_changed:
            base = candidate_base or old_base
            key = raw_key
            if not base:
                raise HTTPException(status_code=400, detail="请填写站点地址")
            if not key:
                raise _input_error("修改站点地址时请重新填写 API Key", "api_key")
            try:
                route = dict(old_profile)
                _apply_account_proxy(route, body.proxy_mode, body.proxy_url, body.proxy_id)
                validated = chat.validate_relay_key(
                    app_id, base, key, None if base_changed else old_credential.get("headers"),
                    proxy_profile=route,
                )
            except chat.ChatError as exc:
                raise _input_error(exc.message, exc.field) from None
            new_credential = validated["credential"]
            key = new_credential["api_key"]
            new_profile = validated["profile"]
            if base_changed:
                credential = new_credential
                profile = new_profile
            else:
                # Keep the existing web session and key bindings when updating/replacing a key.
                for field in ("cookie", "token", "access_token", "refresh_token", "user_id", "email",
                              "relay_keys", "bound_key_ids", "active_key_id"):
                    if field in old_credential:
                        new_credential[field] = old_credential[field]
                if raw_key:
                    relay_keys = new_credential.setdefault("relay_keys", []) if db.relay_has_session(app_id, new_credential) else None
                    if isinstance(relay_keys, list):
                        match = next((item for item in relay_keys if isinstance(item, dict)
                                      and item.get("key") == key), None)
                        if match is None:
                            match = {
                                "id": f"manual-{secrets.token_hex(3)}",
                                "name": "手动 Key",
                                "key": key,
                                "group": "",
                                "multiplier": new_credential.get("key_multiplier"),
                            }
                            relay_keys.append(match)
                        else:
                            match["multiplier"] = new_credential.get("key_multiplier")
                        match_id = str(match.get("id"))
                        bound = [str(item) for item in (old_credential.get("bound_key_ids") or [])
                                 if str(item) in {str(k.get("id")) for k in relay_keys if isinstance(k, dict)}]
                        if match_id not in bound:
                            bound.append(match_id)
                        login.apply_relay_keys(new_credential, relay_keys, bound)
                    else:
                        new_credential["api_key"] = key
                        new_credential["key_multiplier"] = validated["credential"].get("key_multiplier")
                credential = new_credential
                profile = {**old_profile, **new_profile}
    proxy_changed = False
    if body.proxy_id is not None or body.proxy_mode is not None or body.proxy_url is not None:
        base_profile = dict(profile if profile is not None else old_profile)
        proxy_changed = _apply_account_proxy(base_profile, body.proxy_mode, body.proxy_url, body.proxy_id)
        profile = base_profile
    elif profile is not None:
        # 仅更新凭据时保留原账户代理配置
        for field in ("proxy_id", "proxy_mode", "proxy_url"):
            if field in old_profile and field not in profile:
                profile[field] = old_profile[field]
    try:
        rules = db.normalize_account_rules(body.rules) if body.rules is not None else None
        checkin_supported = providers.relay_has_session(
            app_id, credential if credential is not None else old_credential
        )
        enabled_checkin = body.enabled_checkin
        enabled_test = body.enabled_test
        if rules is not None:
            if not checkin_supported:
                rules.pop("checkin", None)
            if "checkin" in rules:
                enabled_checkin = bool(rules["checkin"].get("enabled", True))
            if "test" in rules:
                enabled_test = bool(rules["test"].get("enabled", True))
                if app_id == db.OPENAI_APP and rules["test"]["model"].lower().startswith("gpt-image-"):
                    raise _input_error("生图模型请使用独立的生图测试", "rules")
            elif enabled_test is None:
                enabled_test = True  # Removed override: inherit the global switch.
        if not checkin_supported:
            enabled_checkin = False
        db.update_account(
            account_id,
            name=name,
            credential=credential,
            profile=profile,
            rules=rules,
            enabled_checkin=enabled_checkin,
            enabled_test=enabled_test,
        )
        if login_update is not None and credential is None:
            if not db.update_official_login_fields(
                account_id, existing.get("_official_credential_id"), login_update
            ):
                raise HTTPException(status_code=409, detail="ChatGPT 凭据已变更，请刷新后重试")
        if dots_change is not None:
            try:
                dot_bridge.set_enabled(account_id, dots_change)
            except dot_bridge.DotError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        if credential is not None or proxy_changed or dots_change is not None:
            chat.invalidate_models(account_id)
            with _balance_lock:
                _balance_cache.pop(account_id, None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except sqlite3.IntegrityError:
        raise _input_error("该应用下已存在同名账户", "name") from None
    return {"account": db.get_account(account_id)}


def _relay_updated(account_id: int) -> dict[str, Any]:
    chat.invalidate_models(account_id)
    with _balance_lock:
        _balance_cache.pop(account_id, None)
    return {"account": db.get_account(account_id)}


@app.post("/api/accounts/{account_id}/relay-keys/sync", dependencies=[Depends(_account_access)])
def api_sync_relay_keys(
    account_id: int,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:update")),
) -> dict[str, Any]:
    try:
        login.sync_relay_keys(account_id)
    except login.LoginError as exc:
        raise _input_error(exc.message, exc.field, exc.status_code) from None
    return _relay_updated(account_id)


@app.post("/api/accounts/{account_id}/relay-keys", dependencies=[Depends(_account_access)])
def api_relay_keys(
    account_id: int,
    body: RelayBindBody,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:update")),
) -> dict[str, Any]:
    with login.relay_lock(account_id):
        return _bind_relay_keys(account_id, body)


def _bind_relay_keys(account_id: int, body: RelayBindBody) -> dict[str, Any]:
    existing = db.get_account_secret(account_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    if existing["app"] not in db.RELAY_APPS:
        raise HTTPException(status_code=400, detail="仅中转站账户支持绑定 API Key")
    credential = dict(existing["credential"])
    relay_keys = credential.get("relay_keys")
    if not isinstance(relay_keys, list) or not relay_keys:
        raise HTTPException(status_code=400, detail="该账户没有可绑定的 Key，请重新登录中转站或手动添加 Key")
    available = {k["id"] for k in relay_keys if k.get("key")}
    if set(body.key_ids or []) - available:
        raise _input_error("所选 Key 已失效，请重新同步")
    login.apply_relay_keys(credential, relay_keys, body.key_ids, body.active_key_id)
    if body.active_key_id is not None and body.active_key_id != credential["active_key_id"]:
        raise _input_error("请先绑定该 Key")
    profile = existing["profile"]
    if existing["credential"].get("api_key") != credential.get("api_key"):
        profile.pop("selected_model", None)
    db.update_account(account_id, credential=credential, profile=profile)
    return _relay_updated(account_id)


@app.delete("/api/accounts/{account_id}")
def api_delete_account(
    account_id: int,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:delete")),
) -> dict[str, Any]:
    row = db.get_account(account_id)
    if row and row["pending"]:
        if _user["role"] != "superadmin":
            raise HTTPException(403, "仅超管可删除待审核申请")
        if not db.delete_account(account_id, actor=_user, pending_only=True):
            raise HTTPException(409, "申请已处理")
    elif not db.delete_account(account_id):
        raise HTTPException(status_code=404, detail="账户不存在")
    chat.invalidate_models(account_id)
    with _balance_lock:
        _balance_cache.pop(account_id, None)
    return {"ok": True}


@app.post("/api/accounts/{account_id}/run/{kind}", dependencies=[Depends(_account_access)])
def api_run_account(
    account_id: int,
    kind: str,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:execute")),
) -> dict[str, Any]:
    if kind not in ("test", "checkin"):
        raise HTTPException(status_code=400, detail="任务类型只能是 test 或 checkin")
    if db.get_account(account_id) is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    run = service.run_account_job(account_id, kind, trigger="manual")
    if run is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    return {"run": run}


@app.post("/api/accounts/{account_id}/run/{kind}/stream", dependencies=[Depends(_account_access)])
def api_run_account_stream(
    account_id: int,
    kind: str,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:execute")),
) -> StreamingResponse:
    if kind not in ("test", "checkin"):
        raise HTTPException(status_code=400, detail="任务类型只能是 test 或 checkin")
    if db.get_account(account_id) is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    return StreamingResponse(
        service.stream_account_job(account_id, kind, trigger="manual"),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.post("/api/accounts/{account_id}/reset-risk", dependencies=[Depends(_account_access)])
def api_reset_risk(
    account_id: int,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:update")),
) -> dict[str, Any]:
    existing = db.get_account_secret(account_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    app = existing["app"]
    credential = dict(existing.get("credential") or {})
    profile = dict(existing.get("profile") or {})
    if app in ("trae", "trae_global"):
        device_id = "".join(
            str(secrets.randbelow(9) + 1 if index == 0 else secrets.randbelow(10))
            for index in range(16)
        )
        credential["device_id"] = device_id
        profile["device_hint"] = "••••" + device_id[-4:]
        profile["device_configured"] = True
        db.update_account(account_id, credential=credential, profile=profile)
    db.clear_cooldown(account_id)
    return {"account": db.get_account(account_id), "message": "已重置设备并解除风控冷却"}


@app.post("/api/actions/run-all")
def api_run_all(
    body: RunAllBody,
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:execute")),
) -> dict[str, Any]:
    if body.kind not in ("test", "checkin"):
        raise HTTPException(status_code=400, detail="任务类型只能是 test 或 checkin")
    ids = db.all_account_ids()
    if body.kind == "checkin":
        checkable: list[int] = []
        for aid in ids:
            secret = db.get_account_secret(aid)
            if secret and providers.relay_has_session(secret["app"], secret["credential"]):
                checkable.append(aid)
        ids = checkable
    started = service.run_accounts_async(ids, body.kind, trigger="manual")
    return {"started": started}


@app.post("/api/login/start")
def api_login_start(
    body: LoginStart,
    request: Request,
    _user: dict[str, Any] = Depends(_submission_user),
) -> dict[str, Any]:
    app_id = body.app.strip()
    if app_id not in providers.APPS:
        raise HTTPException(status_code=400, detail="不支持的应用")
    if app_id == db.OPENAI_APP:
        if not _official_entry_enabled(request, _user):
            raise HTTPException(403, "请先配置可信 HTTPS 管理入口并启用官方 Key 保险库")
        proxy_id = str(body.proxy_id or "").strip()
        if proxy_id and db.find_proxy(db.load_settings(), proxy_id) is None:
            raise _input_error("所选代理不存在，请先在「设置 → 代理设置」中添加", "proxy_id")
        account_id = body.account_id
        if account_id is not None:
            if _user["role"]!="superadmin":
                raise HTTPException(403,"托管申请不能覆盖已有账户")
            existing = db.get_account_secret(account_id)
            if (not existing or existing["app"] != db.OPENAI_APP
                    or existing.get("credential", {}).get("auth_mode") != "chatgpt_oauth"):
                raise _input_error("要更新的 ChatGPT 订阅账户不存在", "account_id")
            if not proxy_id:
                proxy_id = (existing.get("profile") or {}).get("proxy_id")
        try:
            return {"login": login.start_login(
                app_id, proxy_id=proxy_id or None, account_id=account_id, name=body.name,
                dots_enabled=body.dots_enabled,
            )}
        except login.LoginError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    _require_new_proxy(app_id, body.proxy_id)
    if providers.APPS[app_id].get("login_mode") == "relay":
        raise HTTPException(status_code=400, detail="中转站请使用 API Key 添加或账号密码登录")
    if providers.APPS[app_id].get("login_mode") == "manual":
        raise HTTPException(status_code=400, detail="该平台暂未提供一键登录，请使用手动凭据导入")
    try:
        return {"login": login.start_login(app_id, proxy_id=body.proxy_id)}
    except login.LoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"连接上游授权服务失败（{type(exc).__name__}）") from None


@app.post("/api/login/relay")
def api_login_relay(
    body: RelayLoginBody,
    _user: dict[str, Any] = Depends(_submission_user),
) -> dict[str, Any]:
    try:
        result = login.relay_login(body.app.strip(), body.base_url, body.username, body.password, proxy_id=body.proxy_id)
        if not result["account"].get("pending"):
            _relay_updated(result["account"]["id"])
        return {"login": result}
    except login.LoginError as exc:
        raise _input_error(exc.message, exc.field, exc.status_code) from None


@app.get("/api/login/{login_id}")
def api_login_poll(
    login_id: str,
    _user: dict[str, Any] = Depends(_submission_user),
) -> dict[str, Any]:
    try:
        return {"login": login.poll_login(login_id)}
    except login.LoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@app.post("/api/login/{login_id}/callback")
def api_login_callback(
    login_id: str,
    body: TraeCallbackBody,
    request: Request,
    _user: dict[str, Any] = Depends(_submission_user),
) -> dict[str, Any]:
    session = login._SESSIONS.get(login_id)
    if session and session.get("app") == db.OPENAI_APP and not _official_entry_enabled(request, _user):
        raise HTTPException(403, "请先配置可信 HTTPS 管理入口并启用官方 Key 保险库")
    try:
        return {"login": login.submit_trae_callback(login_id, body.callback_url)}
    except login.LoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@app.post("/api/login/{login_id}/cancel")
def api_login_cancel(
    login_id: str,
    _user: dict[str, Any] = Depends(_submission_user),
) -> dict[str, Any]:
    login.cancel_login(login_id)
    return {"ok": True}


@app.get("/api/login/{login_id}/qr.svg")
def api_login_qr(
    login_id: str,
    _user: dict[str, Any] = Depends(_submission_user),
) -> Response:
    try:
        svg = login.qr_svg(login_id)
    except login.LoginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/runs")
def api_runs(
    account_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:read")),
) -> dict[str, Any]:
    visible = _visible_account_ids(_user)
    if visible is not None:
        if account_id is not None:
            if account_id not in visible:
                return _history_view({"runs": []}, _user)
            runs = db.list_runs(account_id, limit)
        else:
            runs = db.list_runs(None, limit, account_ids=visible)
    else:
        runs = db.list_runs(account_id, limit)
    data = {"runs": runs}
    if _user["role"] != "superadmin":
        _redact_chat_content(data)
    return _history_view(data, _user)


@app.get("/api/settings")
def api_get_settings(
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    settings = db.load_settings()
    return {"settings": db.sanitize_settings(settings), "scheduler": scheduler.next_run_info(settings)}


@app.put("/api/settings")
def api_put_settings(
    body: dict[str, Any] = Body(...),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    before = db.load_settings()
    try:
        settings = db.save_settings(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    changed = db.settings_changed_fields(before, settings)
    db.record_settings_history(
        actor_id=_user["id"],
        actor=_user["username"],
        before=before,
        after=settings,
        changed_fields=changed,
        action="update",
    )
    platform_db.log_audit(
        user_id=_user["id"],
        username=_user["username"],
        category="mutate",
        action="settings.update",
        target_type="settings",
        target_id="schedule",
        summary=f"更新系统设置（{len(changed)} 项）"
        + (f"：{', '.join(changed[:8])}" if changed else ""),
        details={"changed_fields": changed},
    )
    return {"settings": db.sanitize_settings(settings), "scheduler": scheduler.next_run_info(settings)}


@app.get("/api/settings/history")
def api_get_settings_history(
    limit: int = Query(default=50, ge=1, le=100),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    return {"history": db.list_settings_history(limit)}


@app.post("/api/settings/history/{history_id}/rollback")
def api_rollback_settings(
    history_id: int,
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    if _user["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="仅超级管理员可回滚系统设置")
    try:
        entry, before, restored = db.rollback_settings_from_history(history_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="设置历史不存在") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    changed = db.settings_changed_fields(before, restored)
    new_entry = db.record_settings_history(
        actor_id=_user["id"],
        actor=_user["username"],
        before=before,
        after=restored,
        changed_fields=changed,
        action="rollback",
        rollback_of=history_id,
    )
    platform_db.log_audit(
        user_id=_user["id"],
        username=_user["username"],
        category="mutate",
        action="settings.rollback",
        target_type="settings",
        target_id=history_id,
        summary=f"回滚系统设置到历史记录 #{history_id}（{len(changed)} 项变更）",
        details={"history_id": history_id, "changed_fields": changed},
    )
    return {
        "settings": db.sanitize_settings(restored),
        "scheduler": scheduler.next_run_info(restored),
        "history": new_entry,
    }


@app.post("/api/settings/smtp/test")
def api_test_smtp(
    body: SmtpTestBody,
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    try:
        auth.test_smtp(body.to_email, body.smtp)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True}


def _status_daily(days: int = 60, account_ids: set[int] | None = None) -> dict[str, Any]:
    runs = db.status_runs(days)
    with db.db() as conn:
        pending = {r[0] for r in conn.execute("SELECT id FROM accounts WHERE pending_by IS NOT NULL")}
    runs = [run for run in runs if run.get("account_id") not in pending]
    accounts = db.list_accounts()
    if account_ids is not None:
        runs = [run for run in runs if int(run.get("account_id") or 0) in account_ids]
        accounts = [a for a in accounts if int(a["id"]) in account_ids]
    meta_by_id = {int(a["id"]): a for a in accounts}
    grouped: dict[int, dict[str, dict[str, Any]]] = {}
    for run in runs:
        aid = int(run.get("account_id") or 0)
        if run.get("app"):
            if aid not in meta_by_id:
                meta_by_id[aid] = {"id":aid}
                accounts.append(meta_by_id[aid])
            meta_by_id[aid].update(name=run.get("account_name") or "—",app=run["app"],
                                   archived_app=run.get("app_info") or {})
        day = str(run.get("created_at") or "")[:10]
        if not day:
            continue
        bucket = grouped.setdefault(aid, {}).setdefault(
            day,
            {
                "runs": 0,
                "ok": 0,
                "failed": 0,
                "info": 0,
                "duration_ms": 0,
                "tokens": 0,
                "credits": 0.0,
                "has_credits": False,
                "events": [],
            },
        )
        status = run.get("status") or ""
        bucket["runs"] += 1
        if status in ("success", "already"):
            bucket["ok"] += 1
        elif status == "failed":
            bucket["failed"] += 1
        else:
            bucket["info"] += 1
        duration = int(run.get("duration_ms") or 0)
        bucket["duration_ms"] += duration
        details = run.get("details") if isinstance(run.get("details"), dict) else {}
        metrics = details.get("metrics") if isinstance(details.get("metrics"), dict) else {}
        tokens = metrics.get("tokens")
        if tokens is None:
            tokens = details.get("tokens_used") or 0
        try:
            tokens = int(tokens or 0)
        except (TypeError, ValueError):
            tokens = 0
        bucket["tokens"] += tokens
        credits = metrics.get("credits")
        if credits is None:
            for key in ("credits", "credit", "quota_awarded", "today_credit", "reward_credits"):
                value = details.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    credits = value
                    break
        if isinstance(credits, (int, float)) and not isinstance(credits, bool):
            bucket["credits"] += float(credits)
            bucket["has_credits"] = True
        bucket["events"].append(
            {
                "id": run.get("id"),
                "time": run.get("created_at"),
                "account_name": run.get("account_name"), "app": run.get("app"),
                "kind": run.get("kind"),
                "trigger": run.get("trigger"),
                "status": status,
                "message": run.get("message"),
                "duration_ms": duration,
                "tokens": tokens,
                "credits": credits if isinstance(credits, (int, float)) and not isinstance(credits, bool) else None,
                "description": details.get("description") or details.get("model") or "",
            }
        )
    output: dict[str, dict[str, Any]] = {}
    for aid, day_map in grouped.items():
        key = str(aid)
        output[key] = {}
        for day, bucket in day_map.items():
            failed = bucket["failed"]
            ok = bucket["ok"]
            info = bucket["info"]
            if failed and ok == 0:
                status = "outage"
            elif failed or info:
                status = "degraded"
            else:
                status = "operational"
            events = bucket["events"][-8:]
            recovery = "无需恢复"
            if failed:
                recovered = False
                events_all = bucket["events"]
                for index, event in enumerate(events_all):
                    if event["status"] != "failed":
                        continue
                    for later in events_all[index + 1 :]:
                        if later["kind"] == event["kind"] and later["status"] in ("success", "already"):
                            recovered = True
                            break
                    if recovered:
                        break
                recovery = "已恢复" if recovered else "未恢复"
            last_event = bucket["events"][-1]
            output[key][day] = {
                "status": status,
                "runs": bucket["runs"],
                "ok": ok,
                "failed": failed,
                "info": info,
                "duration_ms": bucket["duration_ms"],
                "tokens": bucket["tokens"],
                "credits": round(bucket["credits"], 2) if bucket["has_credits"] else None,
                "recovery": recovery,
                "description": last_event.get("description") or last_event.get("message") or "",
                "message": last_event.get("message") or "",
                "last_time": last_event.get("time") or "",
                "events": events,
            }
    today = db.now_cn().date()
    dates = [
        (today - timedelta(days=days - 1 - index)).strftime("%Y-%m-%d")
        for index in range(days)
    ]
    account_rows = []
    for account in accounts:
        app = account.get("archived_app") or providers.APPS.get(account["app"]) or {}
        aid = int(account["id"])
        account_rows.append(
            {
                "id": aid,
                "name": account["name"],
                "app": account["app"],
                "app_short": app.get("short") or account["app"],
                "app_name": app.get("name") or account["app"],
                "icon": app.get("icon") or "",
                "region": app.get("region") or "",
                "daily": output.get(str(aid), {}),
            }
        )
    return {"days": days, "dates": dates, "accounts": account_rows}


def _status_entry(run: dict[str, Any]) -> dict[str, Any]:
    details = run["details"]
    metrics = details.get("metrics") or {}
    return {
        "preview": (f"/api/test-images/{run['account_id']}/{run['id']}"
                    if run["kind"] == "image" and run["status"] == "success"
                    and db.test_image_path(run["account_id"], run["id"]).is_file() else None),
        "id": run["id"], "kind": run["kind"], "trigger": run["trigger"], "status": run["status"],
        "time": run["created_at"], "message": run["message"][:300],
        "response": str(details.get("response") or "")[:400], "duration_ms": run["duration_ms"],
        "tokens": metrics.get("tokens"), "credits": metrics.get("credits", details.get("credit")),
        "model": details.get("model"), "description": details.get("description"), "recovery": details.get("recovery"),
    }


@app.get("/api/test-feed")
async def api_test_feed(_user: dict = Depends(auth.require_permission("accounts:read"))):
    visible = await asyncio.to_thread(_status_visible_account_ids, _user)
    if visible is not None:
        visible = set(visible)
    return StreamingResponse(test_feed.events(visible), media_type="text/event-stream",
                             headers={"Cache-Control":"no-store", "X-Accel-Buffering":"no"})


@app.get("/api/status")
def api_status(
    days: int | None = Query(default=None, ge=1, le=120),
    _user: dict[str, Any] = Depends(auth.require_permission("accounts:read")),
    revision: str | None = None,
) -> Response:
    visible = _status_visible_account_ids(_user)
    if days is not None:
        data = _status_daily(days, visible)
        for row in data["accounts"]:
            _mask_account(row, _user)
        if _user["role"] != "superadmin":
            _redact_chat_content(data)
            _history_view(data, _user)
        raw = json_lib.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return Response(content=raw, media_type="application/json")
    account_ids = db.all_account_ids() if visible is None else sorted(visible)
    with db.db() as conn:
        held = db.auth_holds(conn)
        paused = db.dispatch_paused_many(conn, account_ids, held=held)
        version = (db.status_revision(conn, account_ids, paused, held, _user["role"] == "superadmin")
                   if revision is not None else None)
        if version and revision == version:
            return Response(content='{"unchanged":true}', media_type="application/json",
                            headers={"Cache-Control": "private, no-store"})
    recent = db.recent_runs(account_ids, status_only=True)
    data = {"scope": "chat", "limit": 60, "accounts": [
        {"id": aid, "dispatch_paused": paused[aid], "auth_paused": aid in held, "runs": [_status_entry(run) for run in runs]} for aid, runs in recent.items()
    ]}
    if version:
        data["revision"] = version
    if _user["role"] != "superadmin":
        _redact_chat_content(data)
    raw = json_lib.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Response(content=raw, media_type="application/json", headers={"Cache-Control": "private, no-store"})


@app.get("/favicon.ico")
def favicon() -> Response:
    icon = STATIC_DIR / "icons" / "odai-logo.png"
    if icon.is_file():
        return FileResponse(icon, media_type="image/png")
    return Response(status_code=204)


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# 统一 AI 网关管理接口（账户分组、用户 API Key、模型 OD币定价同步/覆盖、用量日志）
# ---------------------------------------------------------------------------


@app.get("/api/groups")
def api_list_groups(
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    return {"groups": gateway_db.list_groups(is_superadmin=True), "flash_defaults": fv.defaults_payload()}

@app.post("/api/groups")
def api_create_group(
    body: dict[str, Any] = Body(...),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    try:
        group = gateway_db.create_group(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"group": group}


@app.patch("/api/groups/{group_id}")
def api_update_group(
    group_id: int,
    body: dict[str, Any] = Body(...),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    try:
        group = gateway_db.update_group(group_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not group:
        raise HTTPException(status_code=404, detail="分组不存在")
    return {"group": group}


@app.delete("/api/groups/{group_id}")
def api_delete_group(
    group_id: int,
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    if not gateway_db.delete_group(group_id):
        raise HTTPException(status_code=404, detail="分组不存在")
    return {"ok": True}


@app.post("/api/groups/parse-template")
def api_parse_template(
    body: dict[str, Any] = Body(...),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    source = body.get("source")
    if not isinstance(source, str) or not source.strip():
        raise HTTPException(status_code=400, detail="模板内容不能为空")
    try:
        return {"template": fv.parse_template_source(source)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post("/api/groups/parse-skill")
def api_parse_skill(
    body: dict[str, Any] = Body(...),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    source = body.get("source")
    if not isinstance(source, str) or not source.strip():
        raise HTTPException(status_code=400, detail="技能文档不能为空")
    try:
        return {"skill": fv.parse_skill_document(source)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post("/api/groups/parse-pack")
def api_parse_pack(
    body: dict[str, Any] = Body(...),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    raw = body.get("source")
    if raw is None and isinstance(body.get("pack"), (dict, str)):
        raw = body["pack"]
    if isinstance(raw, str) and not raw.strip():
        raw = None
    if raw is None:
        raise HTTPException(status_code=400, detail="提示词包内容不能为空")
    try:
        return {"pack": fv.parse_pack_document(raw)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.get("/api/pricing")
def api_list_pricing(
    search: str = Query(default=""),
    overrides_only: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    gw = db.load_settings().get("gateway") or {}
    data = gateway_db.list_model_prices(search=search, overrides_only=overrides_only, limit=limit, offset=offset)
    data["items"] = [pricing.official_rates.current(row) for row in data["items"]]
    data["last_price_sync_at"] = gw.get("last_price_sync_at") or ""
    data["last_price_sync_count"] = gw.get("last_price_sync_count") or 0
    data["price_sync_source"] = gw.get("price_sync_source") or "litellm"
    return data


@app.get('/api/pricing/adapters')
def api_pricing_adapters(
    refresh: bool = Query(default=False),
    _user: dict[str, Any] = Depends(auth.require_permission('settings:manage')),
) -> dict[str, Any]:
    all_accounts = db.list_accounts()
    accounts = [{k: a[k] for k in ('id', 'name', 'app')} for a in all_accounts]
    if refresh and accounts:
        from concurrent.futures import ThreadPoolExecutor

        def _load(aid: int) -> None:
            try:
                chat.fetch_models_for_account(aid, force=True)
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=min(6, len(accounts))) as pool:
            list(pool.map(_load, [a['id'] for a in accounts]))
    legacy_ids = {a["id"] for a in accounts if a["app"] != db.OPENAI_APP}
    with chat._models_lock:
        cached = {aid: list(row[1]) for aid, row in chat._models_cache.items() if aid in legacy_ids}
    for a in accounts:
        if a["app"] == db.OPENAI_APP:
            snapshot = chat.official_gateway_catalog(a["id"])
            if snapshot is not None:
                rows = list(snapshot[1])
            elif dot_bridge.is_enabled(a["id"]):
                rows = []
            else:
                rows = None
            if rows is not None:
                if dot_bridge.is_enabled(a["id"]) and not any(
                    str(r.get("id") or "").strip().lower() == dot_bridge.MODEL for r in rows
                    if isinstance(r, dict)
                ):
                    rows.append(dot_bridge.model_row())
                cached[a["id"]] = rows
    # Route mappings stay visible even right after a restart, before any directory warm-up.
    routes: dict[int, dict[str, str]] = {}
    for group in gateway_db.list_groups(is_superadmin=True):
        for member in group.get('members') or []:
            aid = member.get('account_id')
            mapping = member.get('model_routes') or {}
            if aid and mapping:
                routes.setdefault(int(aid), {}).update(mapping)
    items = model_registry.directory(accounts, cached, routes)
    with db.db() as conn:
        sources = dict(conn.execute('SELECT model_id,source FROM model_prices'))
    for item in items:
        mid = item['model_id']
        item['price_source'] = sources.get(mid) or sources.get(mid.lower()) or (
            'deepseek' if mid in pricing.official_rates.BASE else 'fallback')
    return {'items':items}


@app.get("/api/route-checks")
def route_matrix(refresh: bool = False, user: dict = Depends(auth.require_permission("settings:manage"))):
    if user["role"] != "superadmin":
        raise HTTPException(403, "仅限超级管理员")
    return route_checks.matrix(api_pricing_adapters(refresh,user)["items"])


@app.post("/api/route-checks")
async def route_test(body: dict, user: dict = Depends(auth.require_permission("settings:manage"))):
    if user["role"] != "superadmin":
        raise HTTPException(403, "仅限超级管理员")
    directory = await asyncio.to_thread(api_pricing_adapters,False,user)
    for item in directory["items"]:
        if item["model_id"] != body.get("model"):
            continue
        for a in item["aliases"]:
            if a["account_id"] == body.get("aid") and a["native_id"] == body.get("native"):
                try:
                    return await route_checks.run(a["account_id"],a["app"],a["native_id"],item["model_id"],body.get("scenario"))
                except ValueError as exc:
                    raise HTTPException(400,str(exc)) from None
    raise HTTPException(404,"请刷新渠道目录")


@app.post("/api/pricing/sync")
def api_sync_pricing(
    body: dict[str, Any] = Body(default={}),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    try:
        return pricing.sync_official_prices(body.get("source"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


@app.put("/api/pricing/{model_id:path}")
def api_upsert_price_override(
    model_id: str,
    body: dict[str, Any] = Body(...),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    try:
        item = gateway_db.upsert_model_price_override(model_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"item": item}


@app.delete("/api/pricing/{model_id:path}")
def api_delete_price(
    model_id: str,
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    if not gateway_db.delete_model_price(model_id):
        raise HTTPException(status_code=404, detail="模型定价不存在")
    return {"ok": True}


from . import community_api
app.include_router(community_api.router)
app.include_router(platform_api.router)


@app.websocket('/api/ws/wallet')
async def wallet_socket(websocket: WebSocket) -> None:
    if not _websocket_origin_allowed(websocket):
        await websocket.close(code=4403)
        return
    token = websocket.cookies.get(auth.COOKIE_NAME)
    user = await asyncio.to_thread(auth.get_user_by_token, token)
    if not user:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    wallet_hub.bind_loop(asyncio.get_running_loop())
    uid = int(user['id'])
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2)
    wallet_hub.register(uid, queue)
    try:
        initial = await asyncio.to_thread(wallet_hub.snapshot, uid)
        await websocket.send_json({'type': 'wallet', **initial, 'ts': int(time.time())})

        watch, changed = asyncio.Event(), asyncio.Event()
        can_keys = auth.has_permission(user, "keys:manage")

        async def reader() -> None:
            while True:
                cmd = await websocket.receive_text()
                if can_keys and cmd in ("groups:on", "groups:off"):
                    if cmd == "groups:on":
                        watch.set()
                    else:
                        watch.clear()
                    changed.set()

        async def writer() -> None:
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=20)
                except asyncio.TimeoutError:
                    active = await asyncio.to_thread(auth.get_user_by_token, token)
                    if not active or int(active['id']) != uid:
                        await websocket.close(code=4401)
                        return
                    data = {'type': 'heartbeat', 'ts': int(time.time())}
                await websocket.send_json(data)

        from . import activity
        tasks = [asyncio.create_task(reader()), asyncio.create_task(writer())]
        accounts = auth.has_permission(user, "accounts:read")
        tasks.append(asyncio.create_task(activity.publish(websocket, user, accounts, watch, changed)))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # A disconnect can also cancel the parent while both children are alive.
            import anyio
            with anyio.CancelScope(shield=True):
                for task in tasks:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for err in results:
                    if isinstance(err,Exception) and not isinstance(err,(WebSocketDisconnect,RuntimeError)):
                        raise err
    finally:
        wallet_hub.unregister(uid, queue)


@app.get("/api/gateway/logs")
def api_gateway_logs(
    group_id: int | None = Query(default=None),
    key_id: int | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    return {
        "logs": gateway_db.list_usage_logs(group_id=group_id, key_id=key_id, limit=limit,
                                           is_superadmin=_user["role"] == "superadmin"),
        "health": gateway_router.health_tracker.snapshot(),
    }


@app.get("/api/gateway/health-summary")
def api_gateway_health_summary(
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    summary = gateway_db.gateway_health_summary()
    summary["health"] = gateway_router.summarize_health(
        gateway_router.health_tracker.snapshot()
    )
    return summary


@app.get("/api/admin/data-retention")
def api_admin_data_retention(
    _user: dict[str, Any] = Depends(auth.require_permission("settings:manage")),
) -> dict[str, Any]:
    from . import retention
    return retention.report()


_card_warm_lock = threading.Lock()
_card_retry = {}


def _warm_group_catalogs(ids):
    # One bounded batch per process, regardless of how many viewers open Keys.
    if not ids or not _card_warm_lock.acquire(False):
        return
    try:
        now = time.monotonic()
        for aid in list(_card_retry):
            if _card_retry[aid] <= now:
                del _card_retry[aid]
        batch = [aid for aid in ids if aid not in _card_retry][:16]
        if batch:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as pool:
                def load(aid):
                    try:
                        chat.fetch_models_for_account(aid)
                    except Exception:
                        _card_retry[aid] = time.monotonic() + 60
                list(pool.map(load, batch))
    finally:
        _card_warm_lock.release()


@app.get("/api/my/group-cards")
def group_cards(user: dict = Depends(auth.require_permission("keys:manage"))):
    from .activity import visible_groups
    visible = visible_groups(user)
    today = db.today_str()
    with db.db() as conn:
        usage = {r["group_id"]:dict(r) for r in conn.execute("""
            SELECT group_id, COUNT(*) calls, SUM(prompt_tokens) input,
            SUM(completion_tokens) output, SUM(cache_read_tokens) read, SUM(cache_write_tokens) write
            FROM gateway_usage_logs WHERE created_at>=? AND created_at<? GROUP BY group_id
        """, (today, today+" 24:00:00"))}
        members = conn.execute("""
            SELECT g.id, g.price_factor, g.flash_variant, g.allowed_models, m.account_id, a.app, a.profile AS account_profile,
                   m.model_routes
            FROM account_groups g LEFT JOIN account_group_members m ON m.group_id=g.id AND m.enabled=1
            LEFT JOIN accounts a ON a.id=m.account_id WHERE g.enabled=1
            ORDER BY g.id,m.priority DESC,m.account_id""").fetchall()
    import json
    cards, rules, catalogs, cold = {}, {}, {}, {}
    markets = {}
    for r in members:
        gid = r["id"]
        if f"g:{gid}" not in visible:
            continue
        if gid not in cards:
            rules[gid] = gateway_db.normalize_model_list(json.loads(r["allowed_models"]))
            cards[gid] = dict(usage=usage.get(gid, {}), models={}, prices={})
        if not r["app"]:
            continue
        k = (r["account_id"], r["model_routes"])
        if k not in catalogs:
            profile = json.loads(r["account_profile"]) if r["account_profile"] else {}
            catalogs[k] = pricing.member_catalog(dict(
                account_id=k[0], app=r["app"],
                model_routes=model_registry.public_routes(json.loads(k[1])),
                _dots_enabled=bool(isinstance(profile, dict) and profile.get("dots_enabled") is True),
            ))
        if r["app"] == db.OPENAI_APP:
            needs_directory = db.official_keys_enabled() and not pricing.official_catalog_fresh(k[0])
        else:
            needs_directory = not json.loads(k[1]) and not chat.wb_catalog_fresh(k[0])
        if needs_directory:
            if _card_retry.get(k[0], 0) > time.monotonic():
                cards[gid]["failed"] = True
            else:
                cards[gid]["loading"] = True
                cold.setdefault(k[0], None)
        for mid in catalogs[k]:
            if mid == fv.ALIAS:
                continue
            if gateway_router.model_matches_rules(mid, rules[gid]):
                cards[gid]["models"].setdefault(mid, r["app"])
                if mid in cards[gid]["prices"]:
                    continue
                meta = catalogs[k][mid]
                image = meta.get("kind") == "image"
                native = meta.get("_native",mid) if r["app"] == db.OPENAI_APP else None
                if not image and (mid,native) not in markets:
                    markets[mid,native] = pricing.official_market_price(native,mid,{}) if native else pricing.resolve_model_price(mid)
                market = markets.get((mid,native))
                if image or market:
                    cards[gid]["prices"][mid] = pricing.tariff(mid,r["price_factor"],market=market,image=image)
    for gid in {r["id"] for r in members if r["flash_variant"]}:
        card = cards.get(gid)
        if card and fv.BASE in card["models"]:
            card["models"][fv.ALIAS] = card["models"][fv.BASE]
            if fv.BASE in card["prices"]:
                card["prices"][fv.ALIAS] = card["prices"][fv.BASE]
    if cold and not _card_warm_lock.locked():
        threading.Thread(target=_warm_group_catalogs,args=(cold,),daemon=True).start()
    return {"cards":cards}


@app.get("/api/my/groups")
def api_my_groups(
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    gw = db.load_settings().get("gateway") or {}
    is_admin = user["role"] == "superadmin"
    groups = gateway_db.list_groups(user_id=user["id"], is_superadmin=is_admin)
    for g in groups:
        g.pop("members", None)
        g.pop("allowed_user_ids", None)
    group_apps = {g["id"]: [] for g in groups}
    previews = {}
    with db.db() as conn:
        if not is_admin:
            for row in conn.execute("SELECT id,name,description,visibility,price_factor FROM account_groups WHERE enabled=1 AND visibility='exclusive' ORDER BY id"):
                if row["id"] not in group_apps:
                    previews[row["id"]] = dict(row, preview=True, apps=[])
        for gid, app_id in conn.execute("""
            SELECT m.group_id, a.app FROM account_group_members m JOIN accounts a ON a.id=m.account_id
            WHERE m.enabled=1 ORDER BY m.priority DESC, m.weight DESC, m.account_id
        """):
            if gid in previews and app_id in providers.APPS:
                apps = previews[gid]["apps"]
                if not any(a["id"] == app_id for a in apps):
                    apps.append({k: providers.APPS[app_id].get(k) for k in ("id","short","icon")})
            if gid in group_apps and app_id not in group_apps[gid]:
                group_apps[gid].append(app_id)
    return {
        "groups": groups,
        "previews": list(previews.values()),
        "group_apps": {gid: [{k: providers.APPS[a].get(k) for k in ("id", "short", "icon")}
                             for a in ids if a in providers.APPS] for gid, ids in group_apps.items()},
        "gateway": {
            "enabled": bool(gw.get("enabled", True)),
            "api_prefix": gw.get("api_prefix") or "/v1",
            "public_base_url": gw.get("public_base_url") or "",
            "currency_name": gw.get("currency_name") or "OD币",
        },
    }


@app.get("/api/my/keys")
def api_my_keys(
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    return {"keys": gateway_db.list_gateway_keys(user_id=user["id"])}


@app.post("/api/my/keys")
def api_create_my_key(
    response: Response,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    try:
        key_item, raw_key = gateway_db.create_gateway_key(
            user["id"], body, is_superadmin=(user["role"] == "superadmin")
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    if body.get("masked_only"):
        return {"key": key_item}
    return {"key": key_item, "raw_key": raw_key}


@app.post("/api/my/keys/{key_id}/copy")
def api_copy_my_key(
    key_id: int,
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> Response:
    raw = gateway_db.owner_key_copy(key_id, user["id"])
    if raw is None:
        raise HTTPException(status_code=404, detail="该 Key 无法复制")
    return JSONResponse({"value": raw}, headers={"Cache-Control": "no-store, private"})


@app.patch("/api/my/keys/{key_id}")
def api_update_my_key(
    key_id: int,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    uid = None if user["role"] == "superadmin" else user["id"]
    try:
        key_item = gateway_db.update_gateway_key(key_id, body, user_id=uid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not key_item:
        raise HTTPException(status_code=404, detail="API Key 不存在或无权修改")
    return {"key": key_item}


@app.delete("/api/my/keys/{key_id}")
def api_delete_my_key(
    key_id: int,
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    uid = None if user["role"] == "superadmin" else user["id"]
    if not gateway_db.delete_gateway_key(key_id, user_id=uid):
        raise HTTPException(status_code=404, detail="API Key 不存在或无权删除")
    return {"ok": True}


@app.get("/api/my/usage")
def api_my_usage(
    key_id: int | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    user: dict[str, Any] = Depends(auth.require_permission("keys:manage")),
) -> dict[str, Any]:
    return {"logs": gateway_db.list_usage_logs(user_id=user["id"], key_id=key_id, limit=limit,
                                                is_superadmin=user["role"] == "superadmin")}


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def index() -> FileResponse:
    built = STATIC_DIR / "app" / "index.html"
    return FileResponse(
        built if built.is_file() else STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache"},
    )


from . import sharing
app.include_router(sharing.router)
SPA_ROUTES = frozenset({"/start","/hosting","/admin/accounts",
    "/accounts",
    "/profile",
    "/keys",
    "/logs",
    "/community",
    "/redeem",
    "/admin/settings",
    "/admin/groups",
    "/admin/users",
    "/admin/logs",
    "/admin/redeem",
})


@app.api_route("/{full_path:path}", methods=["GET", "HEAD", "POST", "DELETE", "OPTIONS"], include_in_schema=False)
async def dynamic_gateway_catchall(request: Request, full_path: str) -> Response:
    if request.method != "HEAD":
        res = await gateway_api.dispatch_gateway_request(request, full_path)
        if res is not None:
            if request.headers.get("origin"):
                res.headers.setdefault("Access-Control-Allow-Origin", "*")
                res.headers.setdefault(
                    "Access-Control-Expose-Headers",
                    "X-Request-ID, X-ODAI-Cost-OD, X-ODAI-Protocol, X-ODAI-Variant-Template, X-ODAI-Variant-Action, X-ODAI-Variant-Version, X-ODAI-Variant-Skills",
                )
            return res
    norm = "/" + full_path.strip("/")
    if request.method in ("GET", "HEAD") and norm in SPA_ROUTES:
        return index()
    raise HTTPException(status_code=404, detail=api_errors.STATUS_MESSAGES[404])


# Keep HTTP /docs, /redoc and /openapi.json disabled (safe default): the schema
# is generated on demand for tests/tooling via app.openapi() without exposing
# internal routes to unauthenticated HTTP callers.
from . import openapi_contract as _openapi_contract
_openapi_contract.install(app)
