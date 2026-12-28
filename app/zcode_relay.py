"""ZCode signed relay — official zcode CLI wire-face client for GLM models.

Upstream chain (mirrors the official zcode CLI, live-verified):

    access_token (store OAuth JWT, ~1h TTL)
      -> POST api.z.ai/api/auth/z/login            -> biz JWT
      -> GET  api/biz/customer/getCustomerInfo     -> org + project (cached)
      -> GET  api/biz/v1/organization/{o}/projects/{p}/api_keys -> api_key_id
      -> POST .../api_keys/{id}/access_tokens      -> project token (~5 min)
      -> POST api/paas/c1f3a7e2/v2/client          -> privateCipher
         unseal: AES-256-GCM(iv‖ct‖tag, AAD=api_key_id),
                 key = HKDF(project_token, salt, "ed25519_priv") -> PKCS8 Ed25519
      -> POST zcode.z.ai/api/v1/ultra-zai/anthropic/v1/messages
         with the CLI identity header set + V4 signing quartet
         (x-client-ts/-version/-sig/-nonce, x-app-id, x-client-pow)

The upstream speaks the Anthropic Messages protocol; this module adapts
OpenAI-style chat payloads both ways. All crypto constants are pinned from
the official client bundle (see the zgate/model-proxy research).
"""

from __future__ import annotations

import base64
import hashlib
import hmac as hmac_mod
import json
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Iterator

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from . import relay_http, usage as usage_meter

_API_ORIGIN = "https://api.z.ai"
_RELAY_URL = "https://zcode.z.ai/api/v1/ultra-zai/anthropic/v1/messages"
_CLIENT_CONFIGS_URL = "https://zcode.z.ai/api/v1/client/configs"

_KDF_SALT = b"WD_CLIENT_SIGN_KDF_SALT"
_HMAC_INFO = b"getSignKey_hmac"
_ED25519_INFO = b"ed25519_priv"
_PKCS8_ED25519_PREFIX = bytes(
    (0x30, 0x2E, 0x02, 0x01, 0x00, 0x30, 0x05, 0x06, 0x03, 0x2B,
     0x65, 0x70, 0x04, 0x22, 0x04, 0x20)
)

_APP_ID = "zcode"
_DEFAULT_CLIENT_VERSION = "0.17.1"
_CLI_UA = "zcode/" + _DEFAULT_CLIENT_VERSION
_RELAY_TIMEOUT = 120.0
_CN_TZ = timezone(timedelta(hours=8))

_SESSIONS: dict[int, "ZcodeSession"] = {}
_SESSIONS_LOCK = threading.Lock()
_CLIENT_VERSION_CACHE: tuple[float, str] = (0.0, "")
_CLIENT_VERSION_LOCK = threading.Lock()

_STATIC_MODELS = [
    {"id": "glm-5.4", "name": "GLM-5.4"},
    {"id": "glm-5.3", "name": "GLM-5.3"},
    {"id": "glm-5.3-flash", "name": "GLM-5.3-Flash"},
    {"id": "glm-4.6", "name": "GLM-4.6"},
    {"id": "glm-4.5", "name": "GLM-4.5"},
    {"id": "glm-4.5-air", "name": "GLM-4.5-Air"},
]


class ZcodeError(Exception):
    """Relay-chain failure with a user-facing, credential-free message."""

    def __init__(self, message: str, *, code: str = "error") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ZcodeSession:
    access_token: str
    biz_jwt: str
    biz_exp_ms: int
    organization_id: str
    project_id: str
    api_key_id: str
    project_token: str
    project_exp_ms: int
    ed25519_seed: bytes


def _now_ms() -> int:
    return int(time.time() * 1000)


def _jwt_exp_ms(token: str) -> int:
    try:
        payload = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        exp = data.get("exp")
        if isinstance(exp, (int, float)):
            return int(exp * 1000)
    except Exception:
        pass
    return 0


def _hkdf(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    prk = hmac_mod.new(salt or b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm = b""
    block = b""
    counter = 1
    while len(okm) < length:
        block = hmac_mod.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
        counter += 1
    return okm[:length]


def _unseal_ed25519(cipher_b64: str, project_token: str, api_key_id: str) -> bytes:
    try:
        blob = base64.b64decode(cipher_b64)
        if len(blob) <= 28:
            raise ValueError("cipher too short")
        iv, ct_tag = blob[:12], blob[12:]
        key = _hkdf(project_token.encode(), _KDF_SALT, _ED25519_INFO, 32)
        plaintext = AESGCM(key).decrypt(iv, ct_tag, api_key_id.encode())
        pkcs8 = base64.b64decode(plaintext.decode())
        if len(pkcs8) != 48 or pkcs8[:16] != _PKCS8_ED25519_PREFIX:
            raise ValueError("not a PKCS8 Ed25519 key")
        return pkcs8[-32:]
    except ZcodeError:
        raise
    except Exception as exc:
        raise ZcodeError(f"ZCode 签名密钥解封失败：{type(exc).__name__}") from None


def _pow(api_key_id: str, session_id: str, ts: str, max_attempts: int = 1 << 14) -> str | None:
    n = hashlib.sha256(f"{api_key_id}\n{_APP_ID}\n{session_id}\n{ts}".encode()).hexdigest()[:32]
    prefix = secrets.token_hex(12)
    for i in range(max_attempts):
        value = prefix + format(i, "08x")
        if hashlib.sha256(f"{n}\n{value}".encode()).digest()[0] == 0:
            return value
    return None


def _client_version(jwt_token: str, proxy: str | None) -> str:
    with _CLIENT_VERSION_LOCK:
        ts, cached = _CLIENT_VERSION_CACHE
        if cached and time.time() - ts < 3600:
            return cached
    version = _DEFAULT_CLIENT_VERSION
    try:
        kwargs: dict[str, Any] = {"timeout": 10.0, "trust_env": False,
                                  "event_hooks": relay_http.request_hooks(proxy)}
        if proxy:
            kwargs["proxy"] = proxy
        with httpx.Client(**kwargs) as client:
            resp = client.get(
                _CLIENT_CONFIGS_URL,
                headers={"Authorization": f"Bearer {jwt_token}", "user-agent": _CLI_UA},
            )
            if resp.status_code == 200:
                body = resp.json()
                cfgs = ((body.get("data") or {}).get("configs") or {}) if isinstance(body, dict) else {}
                for key in ("min_client_version", "minimum_client_version", "client_version", "version"):
                    val = cfgs.get(key)
                    if isinstance(val, str) and val.strip():
                        version = val.strip()
                        break
    except Exception:
        pass
    with _CLIENT_VERSION_LOCK:
        globals()["_CLIENT_VERSION_CACHE"] = (time.time(), version)
    return version


def _post(client: httpx.Client, url: str, body: dict[str, Any], auth: str | None) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "user-agent": _CLI_UA,
    }
    if auth:
        headers["Authorization"] = auth
    resp = client.post(url, headers=headers, json=body)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    code = data.get("code") if isinstance(data, dict) else None
    if resp.status_code != 200 or (code not in (None, 0, 200)):
        msg = str((data or {}).get("msg") or (data or {}).get("message") or "") if isinstance(data, dict) else ""
        raise ZcodeError(f"上游返回异常（HTTP {resp.status_code}，code {code}）：{msg[:120]}", code="upstream")
    return data if isinstance(data, dict) else {}


def _get(client: httpx.Client, url: str, auth: str | None) -> dict[str, Any]:
    headers = {"Accept": "application/json", "user-agent": _CLI_UA}
    if auth:
        headers["Authorization"] = auth
    resp = client.get(url, headers=headers)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    code = data.get("code") if isinstance(data, dict) else None
    if resp.status_code != 200 or (code not in (None, 0, 200)):
        raise ZcodeError(f"上游返回异常（HTTP {resp.status_code}，code {code}）", code="upstream")
    return data if isinstance(data, dict) else {}


def _refresh_access_token(client: httpx.Client, access_token: str) -> str | None:
    """Best-effort rolling refresh of the store access token.

    The official CLI historically had no renewal path (re-login only), but
    api.z.ai exposes /api/auth/z/refresh; try it before declaring the
    session dead so a live session keeps rolling.
    """
    for path in ("/api/auth/z/refresh", "/api/auth/zcode/refresh"):
        try:
            resp = client.post(
                _API_ORIGIN + path,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json={"token": access_token},
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, dict) or data.get("code") not in (None, 0, 200):
                continue
            payload = data.get("data") if isinstance(data.get("data"), dict) else data
            fresh = str((payload or {}).get("access_token") or (payload or {}).get("accessToken") or "").strip()
            if fresh and _jwt_exp_ms(fresh) > _now_ms():
                return fresh
        except httpx.HTTPError:
            continue
    return None


def _resolve_location(client: httpx.Client, biz_jwt: str, cached: dict[str, Any] | None) -> tuple[str, str, str]:
    if cached:
        org = str(cached.get("organization_id") or "")
        proj = str(cached.get("project_id") or "")
        key_id = str(cached.get("api_key_id") or "")
        if org and proj and key_id:
            return org, proj, key_id
    info = _get(client, _API_ORIGIN + "/api/biz/customer/getCustomerInfo", f"Bearer {biz_jwt}")
    orgs = (info.get("data") or {}).get("organizations") or info.get("organizations") or []
    org = next(
        (o for o in orgs if isinstance(o, dict) and ("默认机构" in str(o.get("organizationName") or "") or o.get("isDefault"))),
        orgs[0] if orgs else {},
    )
    projects = org.get("projects") or []
    proj_obj = next(
        (p for p in projects if isinstance(p, dict) and ("默认项目" in str(p.get("projectName") or "") or p.get("isDefault"))),
        projects[0] if projects else {},
    )
    org_id = str(org.get("organizationId") or "").strip()
    proj_id = str(proj_obj.get("projectId") or "").strip()
    if not org_id or not proj_id:
        raise ZcodeError("ZCode 机构/项目信息缺失，请在 ZCode 客户端完成一次登录后重试", code="location")
    keys_path = f"/api/biz/v1/organization/{org_id}/projects/{proj_id}/api_keys"
    listing = _get(client, _API_ORIGIN + keys_path, f"Bearer {biz_jwt}")
    entries = listing.get("data") or listing.get("list") or []
    if not isinstance(entries, list):
        entries = []
    entry = next((e for e in entries if isinstance(e, dict) and str(e.get("name") or "") == "zcode-api-key"), None)
    if entry is None:
        entry = next((e for e in entries if isinstance(e, dict) and e.get("apiKey")), None)
    if entry is None:
        created = _post(client, _API_ORIGIN + keys_path, {"name": "zcode-api-key"}, f"Bearer {biz_jwt}")
        data = created.get("data")
        entry = data if isinstance(data, dict) and data.get("apiKey") else next(
            (e for e in (data if isinstance(data, list) else []) if isinstance(e, dict) and e.get("apiKey")), None)
    api_key_id = str((entry or {}).get("apiKey") or (entry or {}).get("id") or "").strip()
    if not api_key_id:
        raise ZcodeError("ZCode API Key 信息缺失，请在 ZCode 客户端完成一次登录后重试", code="location")
    return org_id, proj_id, api_key_id


def ensure_session(
    account_id: int,
    credential: dict[str, Any],
    profile: dict[str, Any],
    proxy: str | None,
    on_credential: Any = None,
) -> ZcodeSession:
    """Return a live signing session, rebuilding the chain as needed."""
    cached_cred = credential.get("zcode_session") if isinstance(credential.get("zcode_session"), dict) else {}
    with _SESSIONS_LOCK:
        mem = _SESSIONS.get(account_id)
    if mem and mem.project_exp_ms - 30_000 > _now_ms():
        return mem

    access_token = str(credential.get("access_token") or "").strip()
    if not access_token:
        raise ZcodeError("ZCode 凭据缺少 access_token，请重新一键登录", code="relogin")

    kwargs: dict[str, Any] = {"timeout": 30.0, "trust_env": False,
                              "event_hooks": relay_http.request_hooks(proxy)}
    if proxy:
        kwargs["proxy"] = proxy
    with httpx.Client(**kwargs) as client:
        # Refresh the store access token when it is (about to be) expired.
        # Non-JWT tokens skip the exp check and let z/login decide.
        token_exp_ms = _jwt_exp_ms(access_token)
        if token_exp_ms and token_exp_ms <= _now_ms() + 30_000:
            fresh = _refresh_access_token(client, access_token)
            if fresh:
                access_token = fresh
                if callable(on_credential):
                    fresh_exp = _jwt_exp_ms(fresh)
                    on_credential({
                        "access_token": fresh,
                        "_profile": {
                            "session_expires_at": datetime.fromtimestamp(
                                fresh_exp / 1000, _CN_TZ
                            ).strftime("%Y-%m-%d %H:%M")
                        } if fresh_exp else {},
                    })
            else:
                raise ZcodeError(
                    "ZCode 官方登录态已过期（官方会话有效期约 1 小时，无可续期接口），"
                    "请重新执行一键登录",
                    code="relogin",
                )

        biz_jwt = str(cached_cred.get("biz_jwt") or "")
        if not biz_jwt or int(cached_cred.get("biz_exp_ms") or 0) <= _now_ms() + 30_000:
            try:
                login = _post(client, _API_ORIGIN + "/api/auth/z/login", {"token": access_token}, None)
            except ZcodeError as exc:
                raise ZcodeError(
                    "ZCode 官方登录态已失效，请重新一键登录", code="relogin",
                ) from exc
            data = login.get("data") if isinstance(login.get("data"), dict) else {}
            biz_jwt = str(data.get("access_token") or data.get("accessToken") or "").strip()
            if not biz_jwt:
                raise ZcodeError("ZCode 业务令牌获取失败，请重新一键登录", code="relogin")
            biz_exp = _jwt_exp_ms(biz_jwt) or (_now_ms() + 3600_000)
        else:
            biz_exp = int(cached_cred.get("biz_exp_ms") or 0)

        org_id, proj_id, api_key_id = _resolve_location(
            client, biz_jwt,
            {
                "organization_id": cached_cred.get("organization_id") or profile.get("zcode_org"),
                "project_id": cached_cred.get("project_id") or profile.get("zcode_project"),
                "api_key_id": cached_cred.get("api_key_id") or profile.get("zcode_api_key_id"),
            },
        )

        mint_path = (
            f"/api/biz/v1/organization/{org_id}/projects/{proj_id}"
            f"/api_keys/{api_key_id}/access_tokens"
        )
        mint = _post(
            client, _API_ORIGIN + mint_path,
            {"clientType": _APP_ID, "clientVersion": _DEFAULT_CLIENT_VERSION},
            f"Bearer {biz_jwt}",
        )
        mint_data = mint.get("data") if isinstance(mint.get("data"), dict) else {}
        project_token = str(mint_data.get("accessToken") or "").strip()
        if not project_token or mint_data.get("enabled") is False:
            raise ZcodeError("ZCode 项目令牌签发失败，请稍后重试", code="mint")
        expires_at = _now_ms() + 300_000
        try:
            if mint_data.get("expiresIn"):
                expires_at = _now_ms() + int(float(mint_data["expiresIn"]) * 1000)
            if mint_data.get("expiresAt"):
                raw = float(mint_data["expiresAt"])
                expires_at = min(expires_at, int(raw if raw > 1e12 else raw * 1000))
            jwt_exp = _jwt_exp_ms(project_token)
            if jwt_exp:
                expires_at = min(expires_at, jwt_exp)
        except (TypeError, ValueError):
            pass

        nonce = secrets.token_hex(16)
        ts = str(_now_ms())
        sig_key = _hkdf(project_token.encode(), _KDF_SALT, _HMAC_INFO, 32)
        sig = base64.b64encode(
            hmac_mod.new(sig_key, f"get_sign_key\n{api_key_id}\n{ts}\n{nonce}".encode(), hashlib.sha256).digest()
        ).decode()
        hs = _post(
            client, _API_ORIGIN + "/api/paas/c1f3a7e2/v2/client",
            {"accessToken": project_token, "nonce": nonce, "sig": sig, "ts": ts},
            project_token,
        )
        cipher = str(((hs.get("data") or {}).get("privateCipher")) or "")
        if not cipher:
            raise ZcodeError("ZCode 签名握手失败（privateCipher 为空）", code="handshake")
        seed = _unseal_ed25519(cipher, project_token, api_key_id)

    session = ZcodeSession(
        access_token=access_token,
        biz_jwt=biz_jwt,
        biz_exp_ms=biz_exp,
        organization_id=org_id,
        project_id=proj_id,
        api_key_id=api_key_id,
        project_token=project_token,
        project_exp_ms=expires_at,
        ed25519_seed=seed,
    )
    with _SESSIONS_LOCK:
        _SESSIONS[account_id] = session
    if callable(on_credential):
        on_credential({
            "zcode_session": {
                "biz_jwt": biz_jwt,
                "biz_exp_ms": biz_exp,
                "organization_id": org_id,
                "project_id": proj_id,
                "api_key_id": api_key_id,
            }
        })
    return session


def invalidate(account_id: int) -> None:
    with _SESSIONS_LOCK:
        _SESSIONS.pop(account_id, None)


def _relay_headers(session: ZcodeSession, client_version: str, session_id: str) -> dict[str, str]:
    ts = str(_now_ms())
    nonce = secrets.token_hex(16)
    pow_value = _pow(session.api_key_id, session_id, ts)
    if pow_value is None:
        raise ZcodeError("ZCode 工作量证明求解失败", code="pow")
    sig_msg = f"{session.api_key_id}\n{ts}\n{client_version}\n{session_id}\n{nonce}"
    sig = base64.b64encode(
        Ed25519PrivateKey.from_private_bytes(session.ed25519_seed).sign(sig_msg.encode())
    ).decode()
    return {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        "authorization": f"Bearer {session.project_token}",
        "user-agent": f"zcode/{client_version}",
        "x-zcode-app-version": client_version,
        "x-title": "zcode",
        "x-client-language": "zh-CN",
        "x-client-timezone": "Asia/Shanghai",
        "x-zcode-agent": "zcode-cli",
        "x-platform": "server",
        "x-os-category": "linux",
        "x-os-version": "unknown",
        "x-request-id": str(uuid.uuid4()),
        "x-zcode-session-type": "main",
        "x-zcode-trace-id": str(uuid.uuid4()),
        "x-query-id": str(uuid.uuid4()),
        "x-zcode-query-source": "user",
        "x-session-id": session_id,
        "x-client-ts": ts,
        "x-client-version": client_version,
        "x-client-sig": sig,
        "x-client-nonce": nonce,
        "x-app-id": _APP_ID,
        "x-client-pow": pow_value,
    }


def _to_anthropic(messages: list[dict[str, Any]], model: str, max_tokens: int | None, stream: bool) -> dict[str, Any]:
    system_parts: list[str] = []
    out_messages: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        content = msg.get("content")
        text = content if isinstance(content, str) else "".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") in ("text", "input_text")
        ) if isinstance(content, list) else str(content or "")
        if role == "system":
            if text:
                system_parts.append(text)
            continue
        if role not in ("user", "assistant"):
            continue
        # Anthropic requires alternating roles; merge consecutive same-role turns.
        if out_messages and out_messages[-1]["role"] == role:
            prev = out_messages[-1]["content"]
            if isinstance(prev, str):
                out_messages[-1]["content"] = prev + "\n" + text
            else:
                prev.append({"type": "text", "text": text})
            continue
        out_messages.append({"role": role, "content": text})
    if not out_messages:
        out_messages = [{"role": "user", "content": "."}]
    elif out_messages[0]["role"] != "user":
        out_messages.insert(0, {"role": "user", "content": "."})
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": max(1, int(max_tokens or 4096)),
        "messages": out_messages,
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    if stream:
        body["stream"] = True
    return body


def _anthropic_usage(data: dict[str, Any], usage: dict[str, Any]) -> None:
    u = data.get("usage")
    if not isinstance(u, dict):
        return
    selected = {k: int(u[k]) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                if isinstance(u.get(k), (int, float))}
    usage_meter.merge(usage, selected)


def chat_stream(
    account_id: int,
    credential: dict[str, Any],
    profile: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    proxy: str | None,
    *,
    max_tokens: int | None = None,
    on_credential: Any = None,
    stream: bool = True,
) -> Iterator[dict[str, Any]]:
    session = ensure_session(account_id, credential, profile, proxy, on_credential)
    jwt_token = str(credential.get("token") or "")
    client_version = _client_version(jwt_token, proxy)
    session_id = "sess_" + secrets.token_hex(8)

    yield {"type": "request"}
    kwargs: dict[str, Any] = {"timeout": httpx.Timeout(_RELAY_TIMEOUT, connect=15.0),
                              "trust_env": False,
                              "event_hooks": relay_http.request_hooks(proxy)}
    if proxy:
        kwargs["proxy"] = proxy
    usage: dict[str, Any] = {}
    with httpx.Client(**kwargs) as client:
        for attempt in range(2):
            headers = _relay_headers(session, client_version, session_id)
            body = _to_anthropic(messages, model, max_tokens, stream)
            with client.stream("POST", _RELAY_URL, headers=headers, json=body) as resp:
                if resp.status_code == 401 and attempt == 0:
                    invalidate(account_id)
                    session = ensure_session(account_id, credential, profile, proxy, on_credential)
                    continue
                if resp.status_code >= 400:
                    raw = resp.read().decode("utf-8", "replace")[:300]
                    if resp.status_code == 401:
                        raise ZcodeError("ZCode 中继鉴权被拒绝（HTTP 401），请重新一键登录", code="relogin")
                    if resp.status_code == 429:
                        raise ZcodeError(f"ZCode 额度或频控受限（HTTP 429）：{raw[:160]}", code="quota")
                    raise ZcodeError(f"ZCode 中继返回 HTTP {resp.status_code}：{raw[:200]}")
                yield {"type": "connected"}
                if not stream:
                    data = resp.json()
                    text = "".join(
                        str(b.get("text") or "") for b in (data.get("content") or [])
                        if isinstance(b, dict) and b.get("type") == "text"
                    )
                    if text:
                        yield {"type": "delta", "text": text}
                    _anthropic_usage(data, usage)
                else:
                    ended = False
                    event = ""
                    for line in resp.iter_lines():
                        if not line:
                            continue
                        line = line.strip()
                        if line.startswith("event:"):
                            event = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue
                        try:
                            chunk = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        if chunk.get("type") == "error" or chunk.get("error"):
                            err = chunk.get("error") if isinstance(chunk.get("error"), dict) else chunk
                            raise ZcodeError(f"ZCode 上游错误：{str(err.get('message') or err)[:160]}")
                        if chunk.get("type") == "message_stop":
                            ended = True
                        if isinstance(chunk.get("message"), dict):
                            _anthropic_usage(chunk["message"], usage)
                        _anthropic_usage(chunk, usage)
                        if event == "content_block_delta" or chunk.get("type") == "content_block_delta":
                            delta = chunk.get("delta") or {}
                            if isinstance(delta, dict):
                                if delta.get("type") == "text_delta" and delta.get("text"):
                                    yield {"type": "delta", "text": delta["text"]}
                                elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                                    yield {"type": "reasoning", "text": delta["thinking"]}
                    if not ended:
                        raise ZcodeError("上游流缺少 message_stop")
                break
    extracted = usage_meter.extract(usage)
    yield {
        "type": "usage",
        "tokens": extracted["prompt_tokens"] + extracted["completion_tokens"],
        **extracted,
        "credits": None,
    }


def list_models(
    account_id: int,
    credential: dict[str, Any],
    profile: dict[str, Any],
    proxy: str | None,
    on_credential: Any = None,
) -> list[dict[str, Any]]:
    """GLM catalog for the relay — live list when the chain is healthy, static
    fallback otherwise (the relay itself authorizes per-request)."""
    rows: list[dict[str, Any]] = []
    try:
        session = ensure_session(account_id, credential, profile, proxy, on_credential)
        kwargs: dict[str, Any] = {"timeout": 20.0, "trust_env": False,
                              "event_hooks": relay_http.request_hooks(proxy)}
        if proxy:
            kwargs["proxy"] = proxy
        with httpx.Client(**kwargs) as client:
            data = _get(client, _API_ORIGIN + "/api/biz/v1/models", f"Bearer {session.biz_jwt}")
            items = data.get("data") if isinstance(data.get("data"), list) else []
            for item in items:
                if isinstance(item, dict) and item.get("id"):
                    rows.append({
                        "id": str(item["id"]),
                        "name": str(item.get("display_name") or item["id"]),
                        "description": "GLM 系列（ZCode 订阅）",
                    })
    except ZcodeError as exc:
        if exc.code == "relogin":
            raise
        rows = []
    if not rows:
        rows = [{**m, "description": "GLM 系列（ZCode 订阅）"} for m in _STATIC_MODELS]
    return rows
