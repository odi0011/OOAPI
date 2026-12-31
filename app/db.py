"""SQLite 存储层：账户、运行记录、设置与调度去重标记。"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
from . import history, pg
from .sqlite_utils import connect as sqlite_connect
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("SIGNIN_PANEL_DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "panel.db"
_DEFAULT_DATA_DIR = DATA_DIR
_DEFAULT_DB_PATH = DB_PATH

# Bump whenever init_db() adds a migration that health checks must require.
# Stored in the SQLite header via PRAGMA user_version.
SCHEMA_VERSION = 1
HEALTH_REQUIRED_TABLES = (
    "accounts",
    "runs",
    "settings",
    "users",
    "sessions",
    "gateway_keys",
    "hosting_accounts",
)
HEALTH_DB_TIMEOUT_SEC = 0.5

DEFAULT_RISK: dict[str, Any] = {
    "enabled": True,
    "max_retries": 2,
    "retry_base_sec": 2.0,
    "retry_max_sec": 20.0,
    "jitter_sec": 0.8,
    "min_interval_sec": 1.0,
    "cooldown_sec": 120,
    "timeout_sec": 20.0,
}

INTERNATIONAL_APPS = {"workbuddy_ai", "codebuddy_ai", "qoder_global", "trae_global", "monkeycode_global", "zcode_global"}
NEWAPI_FAMILY_APPS = (
    "newapi",
    "oneapi",
    "veloera",
    "donehub",
    "onehub",
    "anyrouter",
    "agentrouter",
    "wong",
    "rixapi",
    "superapi",
    "shellapi",
)
RELAY_APPS = (*NEWAPI_FAMILY_APPS, "voapi", "sub2api")
OPENAI_APP = "openai"
OPENAI_API_BASE = "https://api.openai.com/v1"
REAUTH_COOLDOWN_PREFIX = "reauth_required:"
REAUTH_BACKOFF_BASE_SEC = 6 * 3600
REAUTH_BACKOFF_MAX_SEC = 72 * 3600


def _clear_reauth_cooldown(conn: sqlite3.Connection, account_id: int) -> None:
    conn.execute(
        "DELETE FROM cooldowns WHERE account_id=? AND substr(reason, 1, ?) = ?",
        (account_id, len(REAUTH_COOLDOWN_PREFIX), REAUTH_COOLDOWN_PREFIX),
    )


CREDENTIAL_ENC_PREFIX = "enc:v1:"
log = logging.getLogger(__name__)


def _vault_key_value() -> str:
    """Deployment-owned key: prefer the generic key, fall back to the OpenAI key."""
    return (
        os.environ.get("ODAI_CREDENTIAL_KEY", "")
        or os.environ.get("ODAI_OPENAI_CREDENTIAL_KEY", "")
    )


VAULT_PREVIOUS_ENV_NAMES = (
    "ODAI_CREDENTIAL_KEY_PREVIOUS",
    "ODAI_OPENAI_CREDENTIAL_KEY_PREVIOUS",
)


def _split_vault_values(raw: Any) -> list[str]:
    values: list[str] = []
    # Old keys may be supplied as a single value or comma/newline separated list.
    for part in str(raw or "").replace("\n", ",").split(","):
        value = part.strip()
        if value and value not in values:
            values.append(value)
    return values


def _vault_key_candidates() -> list[str]:
    values: list[str] = []
    for raw in (
        _vault_key_value(),
        os.environ.get("ODAI_CREDENTIAL_KEY", ""),
        os.environ.get("ODAI_OPENAI_CREDENTIAL_KEY", ""),
        *(os.environ.get(name, "") for name in VAULT_PREVIOUS_ENV_NAMES),
    ):
        for value in _split_vault_values(raw):
            if value not in values:
                values.append(value)
    return values


def _credential_vault_pairs():
    """Return ordered (raw_key, Fernet) pairs: current key first, old keys after."""
    from cryptography.fernet import Fernet
    pairs = []
    for value in _vault_key_candidates():
        try:
            pairs.append((value, Fernet(value.encode("ascii"))))
        except (ValueError, TypeError, UnicodeError):
            continue
    return pairs


def _credential_vault():
    """Deployment-owned key; never generated implicitly or stored beside the SQLite file."""
    pairs = _credential_vault_pairs()
    return pairs[0][1] if pairs else None


def _official_vault():
    return _credential_vault()


def _official_vaults():
    """Current vault plus any previous-rotation keys, for reading old ciphertext."""
    return [vault for _value, vault in _credential_vault_pairs()]


def official_keys_enabled() -> bool:
    return os.environ.get("ODAI_OPENAI_KEY_ENABLED") == "1" and _official_vault() is not None


def credential_encryption_enabled() -> bool:
    """True when a usable deployment vault key is configured."""
    return _credential_vault() is not None


def vault_key_material() -> bytes | None:
    """Derive a domain-separated HMAC key from the current vault key, if available."""
    pairs = _credential_vault_pairs()
    if not pairs:
        return None
    raw = pairs[0][0].encode("ascii")
    return hashlib.sha256(b"odai-vault-hmac-v1\x00" + raw).digest()


def vault_key_materials() -> list[bytes]:
    """Return HMAC materials for the current key and any configured previous keys."""
    materials: list[bytes] = []
    for raw, _vault in _credential_vault_pairs():
        material = hashlib.sha256(b"odai-vault-hmac-v1\x00" + raw.encode("ascii")).digest()
        if material not in materials:
            materials.append(material)
    return materials


def is_encrypted(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(CREDENTIAL_ENC_PREFIX)
        and len(value) > len(CREDENTIAL_ENC_PREFIX)
    )


def encrypt_text(text: str) -> str:
    """Encrypt UTF-8 text with the current vault; plaintext fallback without a key."""
    if not isinstance(text, str):
        text = str(text)
    if not text or is_encrypted(text):
        return text
    vault = _credential_vault()
    if vault is None:
        return text
    token = vault.encrypt(text.encode("utf-8")).decode("ascii")
    return CREDENTIAL_ENC_PREFIX + token


def decrypt_text(text: str) -> str:
    """Decrypt enc:v1 text using current or configured previous keys; plaintext dual-read."""
    if isinstance(text, (bytes, bytearray)):
        text = text.decode("utf-8")
    if not isinstance(text, str) or not is_encrypted(text):
        return text
    vaults = _official_vaults()
    if not vaults:
        raise ValueError("credential vault is unavailable")
    token = text[len(CREDENTIAL_ENC_PREFIX):].encode("ascii")
    for vault in vaults:
        try:
            return vault.decrypt(token).decode("utf-8")
        except Exception:
            continue
    raise ValueError("encrypted value is invalid")


def _official_decrypt(token: str) -> bytes:
    """Decrypt a raw vault token with the current or a previous rotation key."""
    vaults = _official_vaults()
    if not vaults:
        raise ValueError("credential vault is unavailable")
    raw = str(token).encode("ascii")
    for vault in vaults:
        try:
            return vault.decrypt(raw)
        except Exception:
            continue
    raise ValueError("encrypted value is invalid")


def redeem_code_hash(code: str) -> str:
    """Hash a redeem code for indexed lookup without storing it in plaintext."""
    payload = str(code).encode("utf-8")
    material = vault_key_material()
    if material is not None:
        return hmac.new(material, payload, hashlib.sha256).hexdigest()
    # No vault key (local development/tests only): keep a fixed domain-separated
    # SHA-256 so legacy/plaintext lookup still works. This is lookup-only and
    # gives no confidentiality against database readers.
    return hashlib.sha256(b"odai-redeem-code-v1\x00" + payload).hexdigest()


def redeem_code_hashes(code: str) -> list[str]:
    """Return lookup hashes for the current key and configured previous keys."""
    payload = str(code).encode("utf-8")
    materials = vault_key_materials()
    if not materials:
        return [redeem_code_hash(code)]
    hashes = [hmac.new(material, payload, hashlib.sha256).hexdigest() for material in materials]
    return list(dict.fromkeys(hashes))


_OFFICIAL_OAUTH_KEYS = (
    "auth_mode", "client_id", "access_token", "refresh_token", "id_token", "account_id",
    "user_id", "email", "plan_type", "subscription_expires_at", "expires_at", "last_refresh",
    "earliest_refresh_at", "login_email", "login_password", "totp_secret",
)
_OFFICIAL_LOGIN_KEYS = ("login_email", "login_password", "totp_secret")
_OFFICIAL_LOGIN_LIMITS = {"login_email": 254, "login_password": 1024, "totp_secret": 64}


def _official_oauth_payload(credential: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {"auth_mode": "chatgpt_oauth"}
    for key in _OFFICIAL_OAUTH_KEYS:
        if key == "auth_mode":
            continue
        value = credential.get(key)
        if value is None:
            continue
        if key in ("expires_at", "last_refresh", "earliest_refresh_at"):
            if type(value) in (int, float) and value > 0:
                payload[key] = int(value)
            continue
        if not isinstance(value, str):
            continue
        limit = min(32768, _OFFICIAL_LOGIN_LIMITS.get(key, 32768))
        if len(value) > limit or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("OpenAI 订阅凭据格式无效")
        if value:
            payload[key] = value
    if not payload.get("access_token"):
        raise ValueError("缺少 OpenAI 订阅访问令牌")
    if not payload.get("account_id"):
        raise ValueError("缺少 OpenAI 订阅账号标识")
    return payload


def _official_oauth_id(stored: Any) -> str | None:
    if not isinstance(stored, dict):
        return None
    value = stored.get("official_credential_id")
    return value if isinstance(value, str) and value and value.isascii() else None


def _stored_official_oauth(credential: dict[str, Any]) -> str:
    vault = _official_vault()
    if not official_keys_enabled() or vault is None:
        raise ValueError("官方 Key 保险库未启用")
    payload = _official_oauth_payload(credential)
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    cid = _official_oauth_id(credential) or secrets.token_hex(16)
    stored = {
        "base_url": OPENAI_API_BASE,
        "official_auth_mode": "chatgpt_oauth",
        "official_credential_id": cid,
        "official_oauth_v1": vault.encrypt(blob).decode("ascii"),
    }
    return json.dumps(stored, ensure_ascii=False)


def parse_credential(raw: Any) -> dict[str, Any]:
    """Read both legacy plaintext JSON and encrypted credential envelopes."""
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            log.warning("credential parse failed: invalid encoding")
            return {}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    text = raw
    if is_encrypted(text):
        try:
            text = decrypt_text(text)
        except Exception as exc:
            log.warning("credential decrypt failed: %s", type(exc).__name__)
            return {}
    try:
        value = json.loads(text)
    except (ValueError, TypeError) as exc:
        log.warning("credential JSON parse failed: %s", type(exc).__name__)
        return {}
    if not isinstance(value, dict):
        log.warning("credential JSON has invalid shape")
        return {}
    return value


def dump_credential(app: str, credential: dict[str, Any]) -> str:
    """Serialize a credential for storage; official OpenAI keeps its own format."""
    if app == OPENAI_APP:
        if credential.get("auth_mode") == "chatgpt_oauth":
            return _stored_official_oauth(credential)
        vault = _official_vault()
        key = credential.get("api_key")
        if not official_keys_enabled() or vault is None:
            raise ValueError("官方 Key 保险库未启用")
        if not isinstance(key, str) or not key.isascii() or not key:
            raise ValueError("缺少官方项目 API Key")
        credential = {"base_url": OPENAI_API_BASE,
                      "official_key_v1": vault.encrypt(key.encode("ascii")).decode("ascii")}
        return json.dumps(credential, ensure_ascii=False)
    serialized = json.dumps(credential, ensure_ascii=False)
    if credential_encryption_enabled():
        return encrypt_text(serialized)
    return serialized


def _stored_credentials(app: str, credential: dict[str, Any]) -> str:
    return dump_credential(app, credential)


def parse_settings_value(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            log.warning("settings parse failed: invalid encoding")
            return {}
    if not isinstance(raw, str) or not raw.strip():
        return {}
    text = raw
    if is_encrypted(text):
        try:
            text = decrypt_text(text)
        except Exception as exc:
            log.warning("settings decrypt failed: %s", type(exc).__name__)
            return {}
    try:
        value = json.loads(text)
    except (ValueError, TypeError) as exc:
        log.warning("settings JSON parse failed: %s", type(exc).__name__)
        return {}
    return value if isinstance(value, dict) else {}


def dump_settings_value(settings: dict[str, Any]) -> str:
    serialized = json.dumps(settings, ensure_ascii=False)
    if credential_encryption_enabled():
        return encrypt_text(serialized)
    return serialized


def parse_profile(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        data = copy.deepcopy(raw)
    elif isinstance(raw, (bytes, bytearray)):
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError):
            log.warning("profile JSON parse failed")
            return {}
        if not isinstance(data, dict):
            return {}
    elif isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            log.warning("profile JSON parse failed")
            return {}
        if not isinstance(data, dict):
            return {}
    else:
        return {}
    if "proxy_url_enc" in data:
        encoded = data.pop("proxy_url_enc")
        if isinstance(encoded, str):
            try:
                data["proxy_url"] = decrypt_text(encoded)
            except Exception as exc:
                log.warning("profile proxy_url decrypt failed: %s", type(exc).__name__)
        elif encoded is not None:
            data["proxy_url"] = encoded
    return data


def dump_profile(profile: Any) -> str:
    if not isinstance(profile, dict):
        return json.dumps(profile, ensure_ascii=False)
    data = copy.deepcopy(profile)
    if "proxy_url" in data:
        value = data["proxy_url"]
        if credential_encryption_enabled():
            if value not in (None, ""):
                if isinstance(value, str):
                    data["proxy_url_enc"] = encrypt_text(value)
                else:
                    data["proxy_url_enc"] = encrypt_text(json.dumps(value, ensure_ascii=False))
            data.pop("proxy_url", None)
        elif value in (None, ""):
            data.pop("proxy_url", None)
    return json.dumps(data, ensure_ascii=False)


def _official_credential_revision(stored: Any) -> str | None:
    """An internal version of the randomized ciphertext, never a digest of the key."""
    if not isinstance(stored, dict):
        return None
    cid = _official_oauth_id(stored)
    if cid and isinstance(stored.get("official_oauth_v1"), str) and stored["official_oauth_v1"]:
        return hashlib.sha256(("oauth:" + cid).encode("ascii")).hexdigest()
    token = stored.get("official_key_v1")
    if not isinstance(token, str) or not token or not token.isascii():
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def official_credential_revision(account_id: int) -> str | None:
    """Read committed state shared by workers without decrypting or returning a secret."""
    if not official_keys_enabled():
        return None
    with db() as conn:
        row = conn.execute("SELECT credential FROM accounts WHERE id=? AND app=?", (account_id, OPENAI_APP)).fetchone()
    return _official_credential_revision(_json_loads(row["credential"], {})) if row else None


def _official_runtime_credentials(stored: dict[str, Any]) -> dict[str, Any]:
    from cryptography.fernet import InvalidToken
    runtime = {"base_url": OPENAI_API_BASE}
    vault = _official_vault()
    if not isinstance(stored, dict):
        return runtime
    oauth_token = stored.get("official_oauth_v1")
    if isinstance(oauth_token, str) and oauth_token:
        runtime["auth_mode"] = "chatgpt_oauth"
        if official_keys_enabled() and vault is not None:
            try:
                payload = json.loads(_official_decrypt(oauth_token).decode("utf-8"))
                if isinstance(payload, dict):
                    for key in _OFFICIAL_OAUTH_KEYS:
                        if key in payload and key != "auth_mode":
                            runtime[key] = payload[key]
            except (InvalidToken, UnicodeError, ValueError, TypeError):
                pass  # Locked or damaged envelope: never send a fallback credential.
        return runtime
    token = stored.get("official_key_v1")
    if official_keys_enabled() and vault is not None and isinstance(token, str):
        try:
            runtime["api_key"] = _official_decrypt(token).decode("ascii")
        except (InvalidToken, UnicodeError):
            pass  # Locked or damaged envelope: never send a fallback credential.
    return runtime


def claim_official_oauth_refresh(account_id: int, owner: str, ttl: float = 60.0) -> bool:
    now = time.time()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM official_oauth_refresh_locks WHERE expires_at<=?", (now,))
        previous = conn.execute("SELECT owner FROM official_oauth_refresh_locks WHERE account_id=?", (account_id,)).fetchone()
        if previous and os.path.isdir("/proc/self"):
            match = re.fullmatch(r"browser:([1-9][0-9]*):[0-9]+", previous[0])
            if match and not os.path.exists("/proc/" + match[1]):
                conn.execute("DELETE FROM official_oauth_refresh_locks WHERE account_id=? AND owner=?",
                             (account_id, previous[0]))
        cur = conn.execute(
            "INSERT OR IGNORE INTO official_oauth_refresh_locks(account_id, owner, expires_at) VALUES(?,?,?)",
            (account_id, owner, now + max(5.0, float(ttl))),
        )
        return cur.rowcount == 1


def release_official_oauth_refresh(account_id: int, owner: str) -> None:
    with db() as conn:
        conn.execute(
            "DELETE FROM official_oauth_refresh_locks WHERE account_id=? AND owner=?",
            (account_id, owner),
        )


def update_official_oauth_tokens(account_id: int, expected_credential_id: str | None, bundle: dict[str, Any]) -> bool:
    """Persist rotated tokens without changing the account's stable revision."""
    vault = _official_vault()
    if not official_keys_enabled() or vault is None:
        raise ValueError("官方 Key 保险库未启用")
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT app, credential FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not row or row["app"] != OPENAI_APP:
            return False
        stored = _json_loads(row["credential"], {})
        if not isinstance(stored, dict) or not isinstance(stored.get("official_oauth_v1"), str):
            return False
        cid = _official_oauth_id(stored)
        if expected_credential_id and cid != expected_credential_id:
            return False
        merged = dict(bundle)
        # Preserve vault-stored login material when a token-only bundle is saved.
        try:
            old_payload = json.loads(_official_decrypt(stored["official_oauth_v1"]).decode("utf-8"))
        except Exception:
            old_payload = {}
        if isinstance(old_payload, dict):
            for key in _OFFICIAL_LOGIN_KEYS:
                if not merged.get(key) and isinstance(old_payload.get(key), str) and old_payload[key]:
                    merged[key] = old_payload[key]
        payload = _official_oauth_payload(merged)
        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        new_stored = {
            "base_url": OPENAI_API_BASE,
            "official_auth_mode": "chatgpt_oauth",
            "official_credential_id": cid or secrets.token_hex(16),
            "official_oauth_v1": vault.encrypt(blob).decode("ascii"),
        }
        cur = conn.execute(
            "UPDATE accounts SET credential=? WHERE id=? AND credential=?",
            (json.dumps(new_stored, ensure_ascii=False), account_id, row["credential"]),
        )
        if cur.rowcount > 0:
            _clear_reauth_cooldown(conn, account_id)
        return cur.rowcount > 0


def update_official_login_fields(account_id: int, expected_credential_id: str | None,
                                 fields: dict[str, Any]) -> bool:
    """Attach/replace login email, password and TOTP without touching active tokens."""
    vault = _official_vault()
    if not official_keys_enabled() or vault is None:
        raise ValueError("官方 Key 保险库未启用")
    allowed = {key: value for key, value in fields.items() if key in _OFFICIAL_LOGIN_KEYS}
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT app, credential, profile FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not row or row["app"] != OPENAI_APP:
            return False
        stored = _json_loads(row["credential"], {})
        if not isinstance(stored, dict) or not isinstance(stored.get("official_oauth_v1"), str):
            return False
        cid = _official_oauth_id(stored)
        if expected_credential_id and cid != expected_credential_id:
            return False
        try:
            payload = json.loads(_official_decrypt(stored["official_oauth_v1"]).decode("utf-8"))
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        for key, value in allowed.items():
            if value in (None, ""):
                payload.pop(key, None)
            elif isinstance(value, str):
                payload[key] = value
            else:
                raise ValueError("OpenAI 登录凭据格式无效")
        payload = _official_oauth_payload(payload)
        blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        new_stored = {
            "base_url": OPENAI_API_BASE,
            "official_auth_mode": "chatgpt_oauth",
            "official_credential_id": cid or secrets.token_hex(16),
            "official_oauth_v1": vault.encrypt(blob).decode("ascii"),
        }
        profile = parse_profile(row["profile"])
        for marker in ("official_reauth_required", "official_reauth_reason", "official_reauth_failed_at"):
            profile.pop(marker, None)
        cur = conn.execute(
            "UPDATE accounts SET credential=?, profile=? WHERE id=? AND credential=?",
            (json.dumps(new_stored, ensure_ascii=False), dump_profile(profile),
             account_id, row["credential"]),
        )
        if cur.rowcount > 0:
            _clear_reauth_cooldown(conn, account_id)
        return cur.rowcount > 0


def set_official_reauth_state(account_id: int, required: bool, *, reason: str = "",
                              failed_at: float | None = None) -> None:
    """Persist a safe relogin marker in the account profile, never in credentials."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT profile FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not row:
            return
        profile = parse_profile(row["profile"])
        if required:
            profile["official_reauth_required"] = True
            if reason and re.fullmatch(r"[a-z][a-z0-9_.-]{0,62}", reason):
                profile["official_reauth_reason"] = reason
            if failed_at:
                count = int(profile.get("official_reauth_failures", 0)) if profile.get("official_reauth_failed_at") else 0
                profile["official_reauth_failures"] = min(count + 1, 5)
                profile["official_reauth_failed_at"] = int(failed_at)
        else:
            profile.pop("official_reauth_required", None)
            profile.pop("official_reauth_reason", None)
            profile.pop("official_reauth_failed_at", None)
            profile.pop("official_reauth_failures", None)
        conn.execute("UPDATE accounts SET profile=? WHERE id=?",
                     (dump_profile(profile), account_id))
        if not required:
            _clear_reauth_cooldown(conn, account_id)


LOCAL_PROXY = "http://127.0.0.1:10809"
RULE_DEFAULTS = {"mode": "daily", "start": "00:00", "interval": 60, "weekdays": list(range(1, 8))}
DEFAULT_PROMPT = "ciallo~"
OLD_DEFAULT_PROMPT = "你好，请用一句话介绍你自己"

DEFAULT_AVATARS: list[str] = [
    f"/static/avatars/lorelei-{index:02d}.svg" for index in range(1, 25)
]

DEFAULT_OAUTH_PROVIDER: dict[str, Any] = {
    "enabled": False,
    "client_id": "",
    "client_secret": "",
}

DEFAULT_AUTH_SETTINGS: dict[str, Any] = {
    "registration_enabled": True,
    "require_email_verification": False,
    "email_login_enabled": True,
    "avatar_choice_count": 6,
    "avatar_library": list(DEFAULT_AVATARS),
    "oauth": {
        "github": dict(DEFAULT_OAUTH_PROVIDER),
        "google": dict(DEFAULT_OAUTH_PROVIDER),
        "gitee": dict(DEFAULT_OAUTH_PROVIDER),
    },
}

DEFAULT_SMTP_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "host": "",
    "port": 465,
    "security": "ssl",
    "username": "",
    "password": "",
    "from_name": "ODAI",
    "from_email": "",
}

DEFAULT_GATEWAY_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "api_prefix": "/v1",
    "public_base_url": "",
    "currency_name": "OD币",
    "default_strategy": "smart",
    "max_failover_attempts": 3,
    "circuit_breaker_threshold": 3,
    "circuit_breaker_cooldown_sec": 60,
    "request_timeout_sec": 120.0,
    "price_sync_source": "litellm",
    "fallback_input_per_m": 1.0,
    "fallback_output_per_m": 3.0,
    "last_price_sync_at": "",
    "last_price_sync_count": 0,
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "timezone": "Asia/Shanghai",
    "checkin_enabled": True,
    "checkin_times": ["00:05", "08:05", "12:05", "19:05"],
    "test_enabled": True,
    "test_times": ["09:00", "21:00"],
    "test_rule": {**RULE_DEFAULTS, "test_type": "status"},
    "checkin_rule": {**RULE_DEFAULTS, "skip_checked": False},
    "model_icons": {},
    "client_icons": {},
    "test_description": "",
    "test_descriptions": {},
    "chat_prompt": DEFAULT_PROMPT,
    "auto_test_after_add": True,
    "default_proxy": "",
    "international_proxy": LOCAL_PROXY,
    "proxies": [],
    "app_proxies": {},
    "direct_apps": [],
    "risk": dict(DEFAULT_RISK),
    "app_risk": {},
    "auth": copy.deepcopy(DEFAULT_AUTH_SETTINGS),
    "smtp": copy.deepcopy(DEFAULT_SMTP_SETTINGS),
    "gateway": copy.deepcopy(DEFAULT_GATEWAY_SETTINGS),
}

TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
PROXY_RE = re.compile(r"^(https?|socks5h?)://[^\s/]+", re.IGNORECASE)
RISK_NUMERIC_FIELDS: dict[str, tuple[float, float, bool]] = {
    "max_retries": (0, 10, True),
    "retry_base_sec": (0, 60, False),
    "retry_max_sec": (0, 300, False),
    "jitter_sec": (0, 10, False),
    "min_interval_sec": (0, 120, False),
    "cooldown_sec": (0, 3600, False),
    "timeout_sec": (5, 120, False),
}


def now_cn() -> datetime:
    return datetime.now(TZ)


def now_str() -> str:
    return now_cn().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return now_cn().strftime("%Y-%m-%d")


def ts_to_cn_str(ts: int | float | None) -> str:
    if ts is None or ts == "":
        return ""
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    if val >= 1e12:
        val /= 1000.0
    try:
        return datetime.fromtimestamp(val, TZ).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def normalize_times(values: list[str]) -> list[str]:
    """校验并规范化 HH:MM 列表：去重、排序。"""
    out: set[str] = set()
    for raw in values:
        text = str(raw).strip()
        if not text:
            continue
        if not TIME_RE.match(text):
            raise ValueError("时间格式应为 HH:MM（00:00–23:59）")
        out.add(text)
    if len(out) > 24:
        raise ValueError("触发时间最多设置 24 个")
    return sorted(out)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _risk_number(key: str, value: Any) -> int | float:
    low, high, is_int = RISK_NUMERIC_FIELDS[key]
    if isinstance(value, bool):
        raise ValueError(f"风控参数 {key} 必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"风控参数 {key} 必须是数字") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"风控参数 {key} 必须是有限数字")
    if number < low or number > high:
        raise ValueError(f"风控参数 {key} 应在 {low:g}–{high:g} 之间")
    return int(round(number)) if is_int else round(number, 2)


def _normalize_risk(raw: Any, *, partial: bool = False) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("风控配置必须是对象")
    out: dict[str, Any] = {} if partial else dict(DEFAULT_RISK)
    if raw.get("enabled") is not None:
        out["enabled"] = bool(raw["enabled"])
    for key in RISK_NUMERIC_FIELDS:
        if key in raw and raw[key] not in (None, ""):
            out[key] = _risk_number(key, raw[key])
    return out


def normalize_proxy_text(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parts = [part.strip() for part in re.split(r"[\n,]+", text) if part.strip()]
    if len(parts) > 20:
        raise ValueError("代理地址最多 20 个")
    seen: list[str] = []
    for part in parts:
        if not PROXY_RE.match(part) or any(ch.isspace() for ch in part) or not urlsplit(part).hostname:
            raise ValueError("代理地址格式无效")
        _ = urlsplit(part).port
        if part not in seen:
            seen.append(part)
    return "\n".join(seen)


def normalize_rule(kind: str, raw: dict[str, Any], *, account: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("任务规则必须是对象")
    mode = raw.get("mode", "daily")
    interval = raw.get("interval", 60)
    start = raw.get("start", "00:00")
    weekdays = raw.get("weekdays", list(range(1, 8)))
    if mode not in ("daily", "interval") or not isinstance(start, str) or not TIME_RE.fullmatch(start):
        raise ValueError("请选择有效的执行规则和起始时间")
    if type(interval) is not int or not 1 <= interval <= 1440:
        raise ValueError("间隔应为 1 至 1440 分钟的整数")
    if not isinstance(weekdays, list) or not weekdays or any(type(d) is not int or not 1 <= d <= 7 for d in weekdays):
        raise ValueError("请至少选择一个执行日")
    result = {"mode": mode, "interval": interval, "start": start, "weekdays": sorted(set(weekdays))}
    if kind == "checkin":
        result["skip_checked"] = bool(raw.get("skip_checked"))
    else:
        test_type = raw.get("test_type", "status")
        if test_type not in ("status", "model"):
            raise ValueError("无效的测试类型")
        result["test_type"] = test_type
    if account:
        result["enabled"] = bool(raw.get("enabled", True))
        if not isinstance(raw.get("times"), list):
            raise ValueError("请设置执行时间")
        result["times"] = normalize_times(raw["times"])
        if result["enabled"] and mode == "daily" and not result["times"]:
            raise ValueError("请添加执行时间")
        if kind == "test":
            for name, length in (("prompt", 1000), ("model", 200), ("description", 200)):
                result[name] = str(raw.get(name) or "").strip()[:length]
        result["risk"] = _normalize_risk(raw.get("risk"), partial=True)
    return result


def auth_failure(result="", message="", details=None):
    details = details if isinstance(details, dict) else {}
    return (result in ("AUTH_EXPIRED", "REAUTH_REQUIRED")
            or details.get("status_code") == 401 or details.get("http") == 401
            or details.get("code") in ("subscription_reauth_required", "invalid_upstream_credential", "token_revoked")
            or bool(re.search(r"\bHTTP\s+401\b", str(message), re.I)))


def _init_auth_holds(conn):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_auth_holds'").fetchone():
        return
    # PostgreSQL REAL would round epoch seconds to minutes on a rebuilt table.
    timestamp_type = "DOUBLE PRECISION" if getattr(conn, "postgres", False) else "REAL"
    account_type = "BIGINT" if getattr(conn, "postgres", False) else "INTEGER"
    conn.execute(f"""CREATE TABLE IF NOT EXISTS chat_auth_holds(
        account_id {account_type} PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
        since {timestamp_type} NOT NULL)""")
    # Adopt recent unrecovered failures when upgrading an existing installation.
    for aid, in conn.execute("SELECT id FROM accounts"):
        for status, result, message in conn.execute(
            "SELECT status,result,message FROM runs WHERE account_id=? AND kind='chat' "
            "AND status IN ('failed','success','already') ORDER BY id DESC LIMIT 4", (aid,)):
            if status != "failed":
                break
            if auth_failure(result,message):
                _hold_auth(conn, aid)
                break


def _hold_auth(conn, aid):
    conn.execute("INSERT INTO chat_auth_holds(account_id,since) "
                 "SELECT id,? FROM accounts WHERE id=? ON CONFLICT(account_id) DO UPDATE SET since=excluded.since", (time.time(),aid))


def auth_holds(conn):
    # Some offline reports read databases created before this migration.
    try:
        return {r[0] for r in conn.execute("SELECT account_id FROM chat_auth_holds")}
    except sqlite3.OperationalError as exc:
        if 'no such table' not in str(exc):
            raise
        return set()


def dispatch_paused(conn, aid):
    if aid in auth_holds(conn):
        return True
    # A non-diagnostic run must never clear or cause a chat suspension.
    rows = conn.execute("SELECT status FROM runs WHERE account_id=? AND kind='chat' "
                        "AND status IN ('success','already','failed') ORDER BY id DESC LIMIT 4", (aid,))
    return [r[0] for r in rows] == ["failed"] * 4


def dispatch_paused_many(conn, aids, *, held=None):
    """Batch form of dispatch_paused; returns {aid: bool} for every requested aid."""
    try:
        aid_list = list(dict.fromkeys(int(aid) for aid in (aids or [])))
    except (TypeError, ValueError):
        aid_list = []
    if not aid_list:
        return {}
    statuses = {aid: [] for aid in aid_list}
    try:
        for start in range(0, len(aid_list), 400):
            chunk = aid_list[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            if getattr(conn, "postgres", False):
                rows = conn.execute("""
                    SELECT a.aid, r.status FROM unnest(?::bigint[]) AS a(aid)
                    CROSS JOIN LATERAL (
                        SELECT status FROM runs WHERE account_id=a.aid AND kind='chat'
                        AND status IN ('success','already','failed') ORDER BY id DESC LIMIT 4
                    ) r""", (chunk,)).fetchall()
            else:
                rows = conn.execute(
                    f"""SELECT account_id, status FROM (
                            SELECT account_id, status,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY account_id ORDER BY id DESC
                                   ) AS rn
                              FROM runs
                             WHERE account_id IN ({placeholders})
                               AND kind = 'chat'
                               AND status IN ('success','already','failed')
                        )
                        WHERE rn <= 4
                        ORDER BY account_id, rn""",
                    chunk,
                ).fetchall()
            for account_id, status in rows:
                bucket = statuses.get(account_id)
                if bucket is not None:
                    bucket.append(status)
    except sqlite3.Error:
        return {aid: False for aid in aid_list}
    if held is None:
        held = auth_holds(conn)
    return {
        aid: aid in held or states == ["failed"] * 4
        for aid, states in statuses.items()
    }


def image_rule(raw=None):
    from .openai_provider import IMAGE_TEST_MODELS
    rule = {"enabled": True, "interval": 300, "model": "gpt-image-2",
            "prompt": "Cinematic shot of [百年孤独], deep midnight blue matte, glowing vibrant orange rim lighting, warm orange gradient background, minimalist composition, surreal atmosphere, high contrast duotone, soft shadows, smooth texture, subsurface scattering effect"}
    if raw is not None:
        if not isinstance(raw, dict):
            raise ValueError("生图配置无效")
        rule.update({k:raw[k] for k in rule if k in raw})
    if (type(rule["enabled"]) is not bool or type(rule["interval"]) is not int
            or not 1 <= rule["interval"] <= 10080 or not isinstance(rule["model"], str)
            or rule["model"] not in IMAGE_TEST_MODELS or not isinstance(rule["prompt"], str)
            or not rule["prompt"].strip() or len(rule["prompt"]) > 1000):
        raise ValueError("生图配置无效")
    return rule


def normalize_account_rules(raw: dict[str, Any]) -> dict[str, Any]:
    rules = {kind: normalize_rule(kind, raw[kind], account=True) for kind in ("checkin", "test")
            if raw.get(kind) is not None}
    if raw.get("image") is not None:
        rules["image"] = image_rule(raw["image"])
    return rules


def effective_rule(settings: dict[str, Any], account: dict[str, Any], kind: str) -> dict[str, Any]:
    override = (account.get("rules") or {}).get(kind)
    if override is not None:
        return override
    return {**settings[f"{kind}_rule"], "enabled": settings[f"{kind}_enabled"] and account.get(f"enabled_{kind}", True),
            "times": settings[f"{kind}_times"]}


def normalize_icons(icons: Any) -> dict[str, str]:
    if not isinstance(icons, dict) or len(icons) > 500:
        raise ValueError("模型图标设置无效")
    out = {}
    for key, value in icons.items():
        if not value:
            continue
        if not isinstance(value, str) or len(key) > 256:
            raise ValueError("模型图标设置无效")
        if value.startswith("data:image/png;base64,"):
            if len(value) > 90000 or not base64.b64decode(value[22:], validate=True).startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError("请使用小于 64 KB 的 PNG 图标")
        elif value != 'app' and (not re.fullmatch(r"[a-z0-9-]{1,40}", value) or
                                 not (BASE_DIR / 'static' / 'icons' / 'models' / f'{value}.svg').is_file()):
            raise ValueError("未知的模型图标")
        out[key] = value
    if sum(map(len, out.values())) > 2_000_000:
        raise ValueError("自定义图标总大小过大")
    return out


def normalize_client_icons(icons: Any) -> dict[str, str]:
    if not isinstance(icons, dict) or len(icons) > 500:
        raise ValueError("客户端图标设置无效")
    out = {}
    for key, value in icons.items():
        if not value:
            continue
        if not isinstance(key, str) or not isinstance(value, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", key):
            raise ValueError("客户端图标设置无效")
        if value.startswith("data:image/png;base64,"):
            if len(value) > 90000 or not base64.b64decode(value[22:], validate=True).startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("请使用小于 64 KB 的 PNG 图标")
        elif (
            not re.fullmatch(r"[a-z0-9-]{1,64}", value)
            or not (BASE_DIR / "static" / "icons" / "clients" / f"{value}.svg").is_file()
        ):
            raise ValueError("未知的客户端图标")
        out[key] = value
    if sum(map(len, out.values())) > 2_000_000:
        raise ValueError("自定义客户端图标总大小过大")
    return out


def prompt_pool(values, default):
    if values is None:
        return [default]
    if not isinstance(values, list) or not values or any(
            not isinstance(v, str) or not v.strip() or len(v) > 1000 for v in values):
        raise ValueError("请至少填写一条提示词，每条不超过 1000 字")
    return list(dict.fromkeys(v.strip() for v in values))


def pick_prompt(settings, kind):
    import random
    pool = settings.get(kind + "_prompts")
    if pool:
        return random.choice(pool)
    return settings["chat_prompt"] if kind == "chat" else settings["image_rule"]["prompt"]


def normalize_settings(
    raw: dict[str, Any] | None = None, *, base: dict[str, Any] | None = None
) -> dict[str, Any]:
    merged = copy.deepcopy(DEFAULT_SETTINGS)
    if base:
        merged = _deep_merge(merged, base)
    if raw:
        if not isinstance(raw, dict):
            raise ValueError("设置格式无效")
        merged = _deep_merge(merged, raw)

    out = copy.deepcopy(DEFAULT_SETTINGS)
    out["checkin_enabled"] = bool(merged.get("checkin_enabled", True))
    out["test_enabled"] = bool(merged.get("test_enabled", True))
    out["checkin_times"] = normalize_times(list(merged.get("checkin_times") or []))
    out["test_times"] = normalize_times(list(merged.get("test_times") or []))
    for kind in ("test", "checkin"):
        out[f"{kind}_rule"] = normalize_rule(kind, merged[f"{kind}_rule"])
        if out[f"{kind}_enabled"] and out[f"{kind}_rule"]["mode"] == "daily" and not out[f"{kind}_times"]:
            raise ValueError("请添加执行时间")
    out["model_icons"] = normalize_icons(merged["model_icons"])
    out["client_icons"] = normalize_client_icons(merged.get("client_icons") or {})
    out["test_description"] = str(merged.get("test_description") or "").strip()[:200]
    out["image_rule"] = image_rule(merged.get("image_rule"))
    out["chat_prompt"] = str(merged.get("chat_prompt") or "").strip()[:1000] or DEFAULT_PROMPT
    for kind, default in (("chat", out["chat_prompt"]), ("image", out["image_rule"]["prompt"])):
        field = kind + "_prompts"
        legacy = "chat_prompt" in (raw or {}) if kind == "chat" else "prompt" in ((raw or {}).get("image_rule") or {})
        values = None if legacy and field not in raw else merged.get(field)
        out[field] = prompt_pool(values, default)
    out["chat_prompt"] = out["chat_prompts"][0]
    out["image_rule"]["prompt"] = out["image_prompts"][0]
    out["auto_test_after_add"] = bool(merged.get("auto_test_after_add", True))

    descriptions: dict[str, str] = {}
    raw_desc = merged.get("test_descriptions")
    if isinstance(raw_desc, dict):
        for key, value in raw_desc.items():
            app_key = str(key).strip()[:64]
            text = str(value or "").strip()[:200]
            if app_key and text:
                descriptions[app_key] = text
    out["test_descriptions"] = descriptions

    out["default_proxy"] = normalize_proxy_text(merged.get("default_proxy"))
    out["international_proxy"] = normalize_proxy_text(merged.get("international_proxy")) or LOCAL_PROXY
    direct = merged.get("direct_apps") or []
    if not isinstance(direct, list) or not all(isinstance(key, str) for key in direct):
        raise ValueError("直连应用列表无效")
    out["direct_apps"] = sorted(set(direct) - INTERNATIONAL_APPS)
    proxies: dict[str, str] = {}
    raw_proxies = merged.get("app_proxies")
    if isinstance(raw_proxies, dict):
        for key, value in raw_proxies.items():
            app_key = str(key).strip()[:64]
            if not app_key:
                continue
            normalized = normalize_proxy_text(value)
            if normalized:
                proxies[app_key] = normalized
    out["app_proxies"] = proxies
    out["proxies"] = _normalize_proxy_pool(merged.get("proxies"))
    out["risk"] = _normalize_risk(merged.get("risk"))
    app_risk: dict[str, dict[str, Any]] = {}
    raw_app_risk = merged.get("app_risk")
    if isinstance(raw_app_risk, dict):
        for key, value in raw_app_risk.items():
            app_key = str(key).strip()[:64]
            if not app_key:
                continue
            normalized = _normalize_risk(value, partial=True)
            if normalized:
                app_risk[app_key] = normalized
    out["app_risk"] = app_risk
    out["auth"] = _normalize_auth_settings(
        merged.get("auth"),
        existing=(base or {}).get("auth") if isinstance(base, dict) else None,
    )
    out["smtp"] = _normalize_smtp_settings(
        merged.get("smtp"),
        existing=(base or {}).get("smtp") if isinstance(base, dict) else None,
    )
    out["gateway"] = _normalize_gateway_settings(merged.get("gateway"))
    out["timezone"] = "Asia/Shanghai"
    return out


_AVATAR_DATA_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp|gif|svg\+xml);base64,[A-Za-z0-9+/=]+$", re.IGNORECASE)


def _valid_avatar_src(src: str) -> bool:
    if not src or len(src) > 600_000:
        return False
    if src.startswith("/static/"):
        return ".." not in src and not any(ch.isspace() for ch in src)
    if src.startswith(("http://", "https://")):
        return bool(urlsplit(src).hostname) and not any(ch.isspace() for ch in src)
    return bool(_AVATAR_DATA_RE.fullmatch(src))


def _normalize_oauth_provider(raw: Any, *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    prev = existing if isinstance(existing, dict) else {}
    clear_secret = bool(data.get("clear_client_secret"))
    raw_secret = data.get("client_secret")
    if clear_secret:
        secret = ""
    elif raw_secret is not None and str(raw_secret).strip() != "":
        secret = str(raw_secret).strip()[:300]
    else:
        secret = str(prev.get("client_secret") or "").strip()[:300]
    return {
        "enabled": bool(data.get("enabled", False)),
        "client_id": str(data.get("client_id") or "").strip()[:300],
        "client_secret": secret,
    }


def _normalize_auth_settings(raw: Any, *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    prev = existing if isinstance(existing, dict) else {}
    prev_oauth = prev.get("oauth") if isinstance(prev.get("oauth"), dict) else {}
    raw_oauth = data.get("oauth") if isinstance(data.get("oauth"), dict) else {}
    count = data.get("avatar_choice_count", DEFAULT_AUTH_SETTINGS["avatar_choice_count"])
    if isinstance(count, bool):
        raise ValueError("头像展示数量必须是整数")
    try:
        count_int = int(count)
    except (TypeError, ValueError):
        raise ValueError("头像展示数量必须是整数") from None
    if not 1 <= count_int <= 24:
        raise ValueError("头像展示数量应在 1–24 之间")
    raw_lib = data.get("avatar_library")
    library: list[str] = []
    if isinstance(raw_lib, list):
        for item in raw_lib:
            src = str(item or "").strip()
            if _valid_avatar_src(src) and src not in library:
                library.append(src)
            if len(library) >= 60:
                break
    if not library:
        library = list(DEFAULT_AVATARS)
    return {
        "registration_enabled": bool(data.get("registration_enabled", True)),
        "require_email_verification": bool(data.get("require_email_verification", False)),
        "email_login_enabled": bool(data.get("email_login_enabled", True)),
        "avatar_choice_count": count_int,
        "avatar_library": library,
        "oauth": {
            "github": _normalize_oauth_provider(raw_oauth.get("github"), existing=prev_oauth.get("github")),
            "google": _normalize_oauth_provider(raw_oauth.get("google"), existing=prev_oauth.get("google")),
            "gitee": _normalize_oauth_provider(raw_oauth.get("gitee"), existing=prev_oauth.get("gitee")),
        },
    }


def _normalize_smtp_settings(raw: Any, *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    prev = existing if isinstance(existing, dict) else {}
    port = data.get("port", DEFAULT_SMTP_SETTINGS["port"])
    if isinstance(port, bool):
        raise ValueError("SMTP 端口必须是整数")
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        raise ValueError("SMTP 端口必须是整数") from None
    if not 1 <= port_int <= 65535:
        raise ValueError("SMTP 端口应在 1–65535 之间")
    security = str(data.get("security") or "ssl").strip().lower()
    if security not in ("ssl", "starttls", "none"):
        raise ValueError("SMTP 加密方式无效")
    clear_pw = bool(data.get("clear_password"))
    raw_pw = data.get("password")
    if clear_pw:
        password = ""
    elif raw_pw is not None and str(raw_pw) != "":
        password = str(raw_pw)[:200]
    else:
        password = str(prev.get("password") or "")[:200]
    return {
        "enabled": bool(data.get("enabled", False)),
        "host": str(data.get("host") or "").strip()[:200],
        "port": port_int,
        "security": security,
        "username": str(data.get("username") or "").strip()[:200],
        "password": password,
        "from_name": str(data.get("from_name") or "ODAI").strip()[:80] or "ODAI",
        "from_email": str(data.get("from_email") or "").strip()[:200],
    }


_API_PREFIX_RE = re.compile(r"^/[A-Za-z0-9/_-]{1,48}$")
_PUBLIC_BASE_URL_ERROR = "网关参数 public_base_url 格式无效（需为 http/https URL，不能包含空白、用户信息、查询参数或片段）"


def _normalize_public_base_url(raw: Any) -> str:
    value = str(raw or "").strip().rstrip("/")
    if not value:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value):
        raise ValueError(_PUBLIC_BASE_URL_ERROR)
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise ValueError(_PUBLIC_BASE_URL_ERROR) from None
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
    ):
        raise ValueError(_PUBLIC_BASE_URL_ERROR)
    if len(value) > 200:
        raise ValueError(_PUBLIC_BASE_URL_ERROR)
    return value


def _normalize_gateway_settings(raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    prefix = "/" + str(data.get("api_prefix") or "/v1").strip().strip("/")
    if prefix == "/":
        prefix = "/v1"
    if not _API_PREFIX_RE.fullmatch(prefix) or ".." in prefix or prefix.startswith(("/api/", "/static")) or prefix == "/api":
        raise ValueError("统一 API 后缀格式无效（示例：/v1、/od/v1、/gateway/v1，不能与 /api 或 /static 冲突）")
    strategy = str(data.get("default_strategy") or "smart").strip().lower()
    if strategy not in ("smart", "weighted_rr", "lowest_latency", "priority"):
        raise ValueError("调度策略无效")
    source = str(data.get("price_sync_source") or "litellm").strip().lower()
    if source not in ("litellm", "openrouter", "both"):
        raise ValueError("官方定价同步源无效")
    def _num(key: str, low: float, high: float, is_int: bool) -> int | float:
        val = data.get(key, DEFAULT_GATEWAY_SETTINGS[key])
        if isinstance(val, bool):
            raise ValueError(f"网关参数 {key} 必须是数字")
        try:
            n = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"网关参数 {key} 必须是数字") from None
        if n != n or n < low or n > high:
            raise ValueError(f"网关参数 {key} 应在 {low:g}–{high:g} 之间")
        return int(round(n)) if is_int else round(n, 4)
    return {
        "enabled": bool(data.get("enabled", True)),
        "api_prefix": prefix,
        "public_base_url": _normalize_public_base_url(data.get("public_base_url")),
        "currency_name": "OD币",
        "default_strategy": strategy,
        "max_failover_attempts": _num("max_failover_attempts", 1, 10, True),
        "circuit_breaker_threshold": _num("circuit_breaker_threshold", 1, 20, True),
        "circuit_breaker_cooldown_sec": _num("circuit_breaker_cooldown_sec", 5, 3600, True),
        "request_timeout_sec": _num("request_timeout_sec", 10, 600, False),
        "price_sync_source": source,
        "fallback_input_per_m": _num("fallback_input_per_m", 0, 10000, False),
        "fallback_output_per_m": _num("fallback_output_per_m", 0, 10000, False),
        "last_price_sync_at": str(data.get("last_price_sync_at") or "")[:40],
        "last_price_sync_count": int(data.get("last_price_sync_count") or 0),
    }


def _normalize_proxy_pool(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https", "socks5", "socks5h", "socks4") or not parsed.hostname:
            raise ValueError(f"代理地址无效：{url}")
        region = str(item.get("region") or "").strip()[:32] or "节点"
        pid = str(item.get("id") or "").strip()[:48]
        if not pid or pid in seen_ids:
            pid = f"px_{idx + 1}_{abs(hash((region, url))) % 100000:05d}"
            while pid in seen_ids:
                pid += "x"
        seen_ids.add(pid)
        try:
            port = parsed.port
        except ValueError:
            raise ValueError(f"代理端口无效：{url}") from None
        note = str(item.get("note") or "").strip()[:120]
        out.append({
            "id": pid,
            "region": region,
            "url": url,
            "port": port,
            "note": note,
            "enabled": bool(item.get("enabled", True)),
        })
        if len(out) >= 100:
            break
    return out


def sanitize_settings(settings: dict[str, Any]) -> dict[str, Any]:
    from .openai_provider import IMAGE_TEST_MODELS
    cleaned = copy.deepcopy(settings)
    cleaned["image_models"] = dict(IMAGE_TEST_MODELS)
    smtp = cleaned.get("smtp")
    if isinstance(smtp, dict):
        smtp["has_password"] = bool(smtp.get("password"))
        smtp["password"] = ""
    auth_cfg = cleaned.get("auth")
    if isinstance(auth_cfg, dict) and isinstance(auth_cfg.get("oauth"), dict):
        for prov in ("github", "google", "gitee"):
            p = auth_cfg["oauth"].get(prov)
            if isinstance(p, dict):
                p["has_client_secret"] = bool(p.get("client_secret"))
                p["client_secret"] = ""
    return cleaned


def _sanitize_stored_gateway(raw: Any) -> Any:
    if not isinstance(raw, dict):
        return raw
    data = dict(raw)
    numeric = (
        ("max_failover_attempts", 1, 10, True),
        ("circuit_breaker_threshold", 1, 20, True),
        ("circuit_breaker_cooldown_sec", 5, 3600, True),
        ("request_timeout_sec", 10, 600, False),
        ("fallback_input_per_m", 0, 10000, False),
        ("fallback_output_per_m", 0, 10000, False),
    )
    for key, low, high, is_int in numeric:
        if key not in data:
            continue
        value = data[key]
        valid = False
        if not isinstance(value, bool):
            try:
                number = float(value)
                valid = math.isfinite(number) and low <= number <= high
                if valid and is_int and int(number) != number:
                    valid = False
            except (TypeError, ValueError, OverflowError):
                valid = False
        if not valid:
            log.warning("legacy gateway setting %s invalid; fallback to default", key)
            data[key] = DEFAULT_GATEWAY_SETTINGS[key]
    source = data.get("price_sync_source")
    if source is not None and str(source).strip().lower() not in ("litellm", "openrouter", "both"):
        log.warning("legacy gateway price_sync_source invalid; fallback to default")
        data["price_sync_source"] = DEFAULT_GATEWAY_SETTINGS["price_sync_source"]
    strategy = data.get("default_strategy")
    if strategy is not None and str(strategy).strip().lower() not in ("smart", "weighted_rr", "lowest_latency", "priority"):
        log.warning("legacy gateway default_strategy invalid; fallback to default")
        data["default_strategy"] = DEFAULT_GATEWAY_SETTINGS["default_strategy"]
    return data


@lru_cache(maxsize=64)
def _normalize_stored_settings(raw_text: str) -> dict[str, Any]:
    stored: dict[str, Any] = {}
    if raw_text:
        loaded = parse_settings_value(raw_text)
        if isinstance(loaded, dict) and loaded:
            stored = loaded
            # Previous versions pre-filled the local proxy on three international presets.
            if "international_proxy" not in stored:
                for key in INTERNATIONAL_APPS:
                    if (stored.get("app_proxies") or {}).get(key) == LOCAL_PROXY:
                        stored["app_proxies"].pop(key)
            if "proxies" not in stored:
                seeded: list[dict[str, Any]] = []
                seen_urls: set[str] = set()
                for raw_proxy, default_region in (
                    (stored.get("international_proxy") or LOCAL_PROXY, "美国"),
                    (stored.get("default_proxy") or "", "本地"),
                ):
                    for line in str(raw_proxy).splitlines():
                        u = line.strip()
                        if u and u not in seen_urls:
                            seen_urls.add(u)
                            seeded.append({"id": f"px_seed_{len(seeded) + 1}", "region": default_region, "url": u})
                stored["proxies"] = seeded
    try:
        if isinstance(stored, dict) and "gateway" in stored:
            stored = dict(stored)
            stored["gateway"] = _sanitize_stored_gateway(stored.get("gateway"))
        return normalize_settings(stored)
    except ValueError as exc:
        # 手改数据库或旧版本脏数据：只保留安全的调度字段，其余回落默认值
        log.warning("legacy settings normalization failed; fallback to defaults: %s", exc)
        safe = {
            key: stored.get(key)
            for key in ("checkin_enabled", "checkin_times", "test_enabled", "test_times")
            if key in stored
        }
        try:
            return normalize_settings(safe)
        except ValueError:
            return copy.deepcopy(DEFAULT_SETTINGS)


def load_settings(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    def _load(c: sqlite3.Connection) -> dict[str, Any]:
        row = c.execute("SELECT value FROM settings WHERE key = 'schedule'").fetchone()
        raw = row["value"] if row else ""
        if not isinstance(raw, str):
            raw = "" if raw is None else str(raw)
        # Cache by the stored payload so any settings write invalidates naturally;
        # return a deep copy because a few callers mutate the dict before saving.
        return copy.deepcopy(_normalize_stored_settings(raw))

    if conn is not None:
        return _load(conn)
    with db() as c:
        return _load(c)


def _write_settings(settings: dict[str, Any]) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('schedule', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (dump_settings_value(settings),),
        )


def save_settings(settings: dict[str, Any]) -> dict[str, Any]:
    current = load_settings()
    normalized = normalize_settings(settings, base=current)
    _write_settings(normalized)
    return normalized


SETTINGS_HISTORY_LIMIT = 50


def ensure_settings_history(conn: sqlite3.Connection) -> None:
    if getattr(conn, 'postgres', False):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settings_history (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id       INTEGER,
            actor          TEXT    NOT NULL DEFAULT '',
            action         TEXT    NOT NULL DEFAULT 'update',
            rollback_of    INTEGER,
            changed_fields TEXT    NOT NULL DEFAULT '[]',
            snapshot       TEXT    NOT NULL DEFAULT '{}',
            created_at     TEXT    NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_settings_history_time "
        "ON settings_history(id DESC)"
    )


def settings_changed_fields(
    before: dict[str, Any], after: dict[str, Any]
) -> list[str]:
    """Return dotted paths whose values differ between two settings snapshots."""
    changed: list[str] = []

    def walk(left: Any, right: Any, prefix: str) -> None:
        if isinstance(left, dict) and isinstance(right, dict):
            for key in sorted(set(left) | set(right), key=str):
                path = f"{prefix}.{key}" if prefix else str(key)
                if key not in left or key not in right:
                    changed.append(path)
                else:
                    walk(left[key], right[key], path)
            return
        if left != right:
            changed.append(prefix or "settings")

    walk(before or {}, after or {}, "")
    return changed


def record_settings_history(
    *,
    actor_id: int | None,
    actor: str,
    before: dict[str, Any],
    after: dict[str, Any],
    changed_fields: list[str] | None = None,
    action: str = "update",
    rollback_of: int | None = None,
) -> dict[str, Any]:
    fields = (
        list(changed_fields)
        if changed_fields is not None
        else settings_changed_fields(before, after)
    )
    snapshot = dump_settings_value(sanitize_settings(before))
    now = now_str()
    with db() as conn:
        ensure_settings_history(conn)
        cur = conn.execute(
            """
            INSERT INTO settings_history(
                actor_id, actor, action, rollback_of, changed_fields, snapshot, created_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                actor_id,
                str(actor or "")[:64],
                action,
                rollback_of,
                json.dumps(fields, ensure_ascii=False),
                snapshot,
                now,
            ),
        )
        history_id = int(cur.lastrowid)
        conn.execute(
            """
            DELETE FROM settings_history
            WHERE id NOT IN (
                SELECT id FROM settings_history ORDER BY id DESC LIMIT ?
            )
            """,
            (SETTINGS_HISTORY_LIMIT,),
        )
    return {
        "id": history_id,
        "actor_id": actor_id,
        "actor": str(actor or "")[:64],
        "action": action,
        "rollback_of": rollback_of,
        "changed_fields": fields,
        "created_at": now,
    }


def list_settings_history(limit: int = SETTINGS_HISTORY_LIMIT) -> list[dict[str, Any]]:
    with db() as conn:
        ensure_settings_history(conn)
        rows = conn.execute(
            """
            SELECT id, actor_id, actor, action, rollback_of, changed_fields, created_at
            FROM settings_history ORDER BY id DESC LIMIT ?
            """,
            (max(1, min(100, int(limit))),),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            fields = json.loads(row["changed_fields"] or "[]")
            if not isinstance(fields, list):
                fields = []
        except (ValueError, TypeError):
            fields = []
        out.append(
            {
                "id": int(row["id"]),
                "actor_id": row["actor_id"],
                "actor": row["actor"],
                "username": row["actor"],
                "action": row["action"] or "update",
                "rollback_of": row["rollback_of"],
                "changed_fields": [str(item) for item in fields],
                "created_at": row["created_at"],
            }
        )
    return out


def rollback_settings_from_history(
    history_id: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Restore a stored snapshot while preserving current secret values.

    Returns ``(history_entry, before_settings, restored_settings)``.
    """
    with db() as conn:
        ensure_settings_history(conn)
        row = conn.execute(
            "SELECT * FROM settings_history WHERE id = ?", (history_id,)
        ).fetchone()
    if not row:
        raise KeyError("设置历史不存在")
    snapshot = parse_settings_value(row["snapshot"])
    if not isinstance(snapshot, dict) or not snapshot:
        raise ValueError("设置快照无效")
    entry = {
        "id": int(row["id"]),
        "actor_id": row["actor_id"],
        "actor": row["actor"],
        "action": row["action"] or "update",
        "rollback_of": row["rollback_of"],
        "created_at": row["created_at"],
    }
    current = load_settings()
    payload = copy.deepcopy(snapshot)

    # Sanitized snapshots intentionally omit secrets. Keep the currently stored
    # secret values instead of letting placeholders or stale flags clear them.
    smtp_snapshot = payload.get("smtp")
    if not isinstance(smtp_snapshot, dict):
        smtp_snapshot = {}
    payload["smtp"] = smtp_snapshot
    smtp_snapshot.pop("has_password", None)
    smtp_snapshot["password"] = str(
        ((current.get("smtp") or {}).get("password")) or ""
    )

    auth_snapshot = payload.get("auth")
    if not isinstance(auth_snapshot, dict):
        auth_snapshot = {}
    payload["auth"] = auth_snapshot
    oauth_snapshot = auth_snapshot.get("oauth")
    if not isinstance(oauth_snapshot, dict):
        oauth_snapshot = {}
    auth_snapshot["oauth"] = oauth_snapshot
    current_oauth = (
        (current.get("auth") or {}).get("oauth")
        if isinstance((current.get("auth") or {}).get("oauth"), dict)
        else {}
    )
    for provider in ("github", "google", "gitee"):
        item = oauth_snapshot.get(provider)
        if not isinstance(item, dict):
            item = {}
        item = dict(item)
        item.pop("has_client_secret", None)
        item["client_secret"] = str(
            ((current_oauth.get(provider) or {}).get("client_secret")) or ""
        )
        oauth_snapshot[provider] = item

    try:
        restored = normalize_settings(payload)
    except (ValueError, TypeError, KeyError):
        raise ValueError("设置快照无效") from None
    _write_settings(restored)
    return entry, current, restored


def resolve_risk(settings: dict[str, Any] | None, app: str) -> dict[str, Any]:
    settings = settings or load_settings()
    risk = dict(DEFAULT_RISK)
    risk.update(settings.get("risk") or {})
    override = (settings.get("app_risk") or {}).get(app)
    if isinstance(override, dict):
        risk.update(override)
    return risk


def is_international(app: str, profile: dict[str, Any] | None = None) -> bool:
    if app in INTERNATIONAL_APPS:
        return True
    profile = profile or {}
    if profile.get("region") in ("global", "international", "国际"):
        return True
    for field in ("endpoint", "base_url"):
        try:
            host = (urlsplit(str(profile.get(field) or "")).hostname or "").rstrip(".")
        except ValueError:
            continue
        if any(host == domain or host.endswith("." + domain)
               for domain in ("trae.ai", "qoder.sh", "qoder.com", "workbuddy.ai", "codebuddy.ai")):
            return True
    return False


def find_proxy(settings: dict[str, Any] | None, proxy_id: str | None) -> dict[str, Any] | None:
    pid = str(proxy_id or "").strip()
    if not pid:
        return None
    settings = settings or load_settings()
    for item in settings.get("proxies") or []:
        if isinstance(item, dict) and str(item.get("id") or "") == pid:
            return item
    return None


def proxy_label(settings: dict[str, Any] | None, profile: dict[str, Any] | None = None) -> str:
    prof = profile or {}
    item = find_proxy(settings, prof.get("proxy_id"))
    if prof.get("proxy_id") and (not item or not item.get("enabled", True) or not item.get("url")):
        return "代理不可用"
    if item:
        port = item.get("port")
        return f"{item['region']} :{port}" if port else str(item["region"])
    if str(prof.get("proxy_mode") or "").lower() == "custom":
        return "独立代理"
    return "直连"


def proxy_required(app, profile):
    prof = profile or {}
    return (app in INTERNATIONAL_APPS or bool(prof.get("proxy_id"))
            or str(prof.get("proxy_mode") or "").strip().lower() == "custom")


def resolve_proxies(settings: dict[str, Any] | None, app: str, profile: dict[str, Any] | None = None) -> list[str]:
    prof = profile or {}
    pid = str(prof.get("proxy_id") or "").strip()
    if pid:
        item = find_proxy(settings, pid)
        return [item["url"]] if item and item.get("enabled", True) and item.get("url") else []
    proxy_mode = str(prof.get("proxy_mode") or "").strip().lower()
    if proxy_mode == "custom":
        raw_custom = str(prof.get("proxy_url") or "")
        return [part.strip() for part in raw_custom.splitlines() if part.strip()]
    return []


def read_only(timeout=1):
    if pg.configured():
        return pg.Connection(readonly=True, timeout=timeout)
    return sqlite_connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout, slow_query=False)


@contextmanager
def db() -> Iterator[sqlite3.Connection | pg.Connection]:
    if pg.configured():
        conn = pg.Connection()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except OSError:
        pass
    conn = sqlite_connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    # sqlite3.connect(timeout=15) already configures a 15000ms busy timeout.
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _migration_step(conn: sqlite3.Connection, name: str, action) -> bool:
    savepoint = "mig_" + re.sub(r"[^a-zA-Z0-9_]", "_", name)
    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        changed = bool(action())
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        return changed
    except Exception as exc:
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        except sqlite3.Error:
            pass
        log.warning("secret migration skipped %s: %s", name, type(exc).__name__)
        return False


def migrate_encrypt_secrets(conn: sqlite3.Connection) -> dict[str, int]:
    """Idempotently encrypt legacy plaintext secrets in place (requires a vault key)."""
    stats = {
        "accounts_credential": 0,
        "accounts_profile": 0,
        "settings": 0,
        "redeem_codes": 0,
        "redeem_logs": 0,
    }
    if not credential_encryption_enabled():
        return stats
    tables = {str(row[0]) for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}

    if "accounts" in tables:
        cols = _table_columns(conn, "accounts")
        wanted = [name for name in ("id", "app", "credential", "profile") if name in cols]
        if "id" in wanted:
            rows = conn.execute(f"SELECT {', '.join(wanted)} FROM accounts").fetchall()
            positions = {name: index for index, name in enumerate(wanted)}
            for row in rows:
                aid = row[positions["id"]]
                app = row[positions["app"]] if "app" in positions else ""
                if "credential" in positions:
                    raw_cred = row[positions["credential"]]
                    if isinstance(raw_cred, (bytes, bytearray)):
                        try:
                            raw_cred = bytes(raw_cred).decode("utf-8")
                        except UnicodeDecodeError:
                            raw_cred = None
                    if (
                        app != OPENAI_APP
                        and isinstance(raw_cred, str)
                        and raw_cred
                        and not is_encrypted(raw_cred)
                    ):
                        def encrypt_account_credential(raw_cred=raw_cred, aid=aid):
                            parsed = json.loads(raw_cred)
                            if not isinstance(parsed, dict):
                                raise ValueError("credential is not an object")
                            encrypted = encrypt_text(raw_cred)
                            if encrypted == raw_cred:
                                return False
                            conn.execute(
                                "UPDATE accounts SET credential=? WHERE id=?",
                                (encrypted, aid),
                            )
                            return True

                        if _migration_step(conn, f"account_credential_{aid}",
                                           encrypt_account_credential):
                            stats["accounts_credential"] += 1
                if "profile" in positions:
                    raw_profile = row[positions["profile"]]
                    if isinstance(raw_profile, (bytes, bytearray)):
                        try:
                            raw_profile = bytes(raw_profile).decode("utf-8")
                        except UnicodeDecodeError:
                            raw_profile = None
                    if isinstance(raw_profile, str) and raw_profile:
                        def encrypt_account_profile(raw_profile=raw_profile, aid=aid):
                            loaded = json.loads(raw_profile)
                            if not isinstance(loaded, dict):
                                raise ValueError("profile is not an object")
                            if "proxy_url" not in loaded or loaded.get("proxy_url") in (None, ""):
                                return False
                            updated = dump_profile(loaded)
                            if updated == raw_profile:
                                return False
                            conn.execute(
                                "UPDATE accounts SET profile=? WHERE id=?",
                                (updated, aid),
                            )
                            return True

                        if _migration_step(conn, f"account_profile_{aid}",
                                           encrypt_account_profile):
                            stats["accounts_profile"] += 1

    if "settings" in tables:
        cols = _table_columns(conn, "settings")
        if {"key", "value"} <= cols:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='schedule'"
            ).fetchone()
            if row is not None:
                raw_settings = row[0]
                if isinstance(raw_settings, (bytes, bytearray)):
                    try:
                        raw_settings = bytes(raw_settings).decode("utf-8")
                    except UnicodeDecodeError:
                        raw_settings = None
                if (isinstance(raw_settings, str) and raw_settings
                        and not is_encrypted(raw_settings)):
                    def encrypt_schedule_settings(raw_settings=raw_settings):
                        parsed = json.loads(raw_settings)
                        if not isinstance(parsed, dict):
                            raise ValueError("settings is not an object")
                        encrypted = encrypt_text(raw_settings)
                        if encrypted == raw_settings:
                            return False
                        conn.execute(
                            "UPDATE settings SET value=? WHERE key='schedule'",
                            (encrypted,),
                        )
                        return True

                    if _migration_step(conn, "settings_schedule", encrypt_schedule_settings):
                        stats["settings"] += 1

    if "redeem_codes" in tables:
        cols = _table_columns(conn, "redeem_codes")
        if "code_hash" not in cols:
            try:
                conn.execute("ALTER TABLE redeem_codes ADD COLUMN code_hash TEXT")
                cols.add("code_hash")
            except sqlite3.Error as exc:
                log.warning("secret migration redeem_codes schema skipped: %s", type(exc).__name__)
        try:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_redeem_codes_code_hash "
                "ON redeem_codes(code_hash)"
            )
        except sqlite3.Error as exc:
            log.warning("secret migration redeem_codes index skipped: %s", type(exc).__name__)
        if {"id", "code", "code_hash"} <= cols:
            rows = conn.execute(
                "SELECT id, code, code_hash FROM redeem_codes"
            ).fetchall()
            for row in rows:
                code_id, raw_code, existing_hash = row[0], row[1], row[2]
                if isinstance(raw_code, (bytes, bytearray)):
                    try:
                        raw_code = bytes(raw_code).decode("utf-8")
                    except UnicodeDecodeError:
                        raw_code = None
                if not isinstance(raw_code, str) or not raw_code:
                    continue
                hash_value = existing_hash if isinstance(existing_hash, str) else ""
                if is_encrypted(raw_code):
                    if hash_value:
                        continue

                    def fill_redeem_hash(raw_code=raw_code, code_id=code_id):
                        plain = decrypt_text(raw_code)
                        digest = redeem_code_hash(plain)
                        conn.execute(
                            "UPDATE redeem_codes SET code_hash=? WHERE id=?",
                            (digest, code_id),
                        )
                        return True

                    if _migration_step(conn, f"redeem_hash_{code_id}", fill_redeem_hash):
                        stats["redeem_codes"] += 1
                else:
                    def encrypt_redeem_code(raw_code=raw_code, code_id=code_id,
                                            existing_hash=existing_hash):
                        digest = redeem_code_hash(raw_code)
                        encrypted = encrypt_text(raw_code)
                        if encrypted == raw_code and existing_hash == digest:
                            return False
                        conn.execute(
                            "UPDATE redeem_codes SET code=?, code_hash=? WHERE id=?",
                            (encrypted, digest, code_id),
                        )
                        return True

                    if _migration_step(conn, f"redeem_code_{code_id}", encrypt_redeem_code):
                        stats["redeem_codes"] += 1

    if "redeem_logs" in tables:
        cols = _table_columns(conn, "redeem_logs")
        if {"id", "code"} <= cols:
            rows = conn.execute("SELECT id, code FROM redeem_logs").fetchall()
            for row in rows:
                log_id, raw_code = row[0], row[1]
                if isinstance(raw_code, (bytes, bytearray)):
                    try:
                        raw_code = bytes(raw_code).decode("utf-8")
                    except UnicodeDecodeError:
                        raw_code = None
                if (not isinstance(raw_code, str) or not raw_code
                        or is_encrypted(raw_code)):
                    continue

                def encrypt_log_code(raw_code=raw_code, log_id=log_id):
                    encrypted = encrypt_text(raw_code)
                    if encrypted == raw_code:
                        return False
                    conn.execute(
                        "UPDATE redeem_logs SET code=? WHERE id=?",
                        (encrypted, log_id),
                    )
                    return True

                if _migration_step(conn, f"redeem_log_{log_id}", encrypt_log_code):
                    stats["redeem_logs"] += 1

    return stats


def _rotate_enc_field(raw, *, allow_plaintext: bool = True):
    """Return (value, changed, failed) for an ``enc:v1:`` field."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return raw, False, True
    if raw is None or raw == "":
        return raw, False, False
    if not isinstance(raw, str):
        return raw, False, True
    pairs = _credential_vault_pairs()
    if not pairs:
        return raw, False, True
    if not is_encrypted(raw):
        if not allow_plaintext:
            return raw, False, False
        return encrypt_text(raw), True, False
    token = raw[len(CREDENTIAL_ENC_PREFIX):].encode("ascii")
    try:
        pairs[0][1].decrypt(token)
        return raw, False, False
    except Exception:
        pass
    for _value, vault in pairs[1:]:
        try:
            plain = vault.decrypt(token).decode("utf-8")
        except Exception:
            continue
        new_value = (
            CREDENTIAL_ENC_PREFIX
            + pairs[0][1].encrypt(plain.encode("utf-8")).decode("ascii")
        )
        return new_value, True, False
    return raw, False, True


def _rotate_raw_vault_token(raw):
    """Return (value, changed, failed) for a raw Fernet token (official/dot)."""
    if raw is None or raw == "":
        return raw, False, False
    was_bytes = isinstance(raw, (bytes, bytearray))
    if was_bytes:
        token = bytes(raw)
    elif isinstance(raw, str):
        try:
            token = raw.encode("ascii")
        except UnicodeEncodeError:
            return raw, False, True
    else:
        return raw, False, True
    pairs = _credential_vault_pairs()
    if not pairs:
        return raw, False, True
    try:
        pairs[0][1].decrypt(token)
        return raw, False, False
    except Exception:
        pass
    for _value, vault in pairs[1:]:
        try:
            plaintext = vault.decrypt(token)
        except Exception:
            continue
        new_token = pairs[0][1].encrypt(plaintext)
        return (new_token if was_bytes else new_token.decode("ascii")), True, False
    return raw, False, True


def rotate_credential_secrets(conn: sqlite3.Connection) -> dict[str, int]:
    """Re-encrypt all credential-vault ciphertext under the current primary key.

    Old keys must be configured through ``ODAI_CREDENTIAL_KEY_PREVIOUS`` /
    ``ODAI_OPENAI_CREDENTIAL_KEY_PREVIOUS`` (or the secondary env key).  Rows
    already readable with the current key are left untouched, making repeated
    runs idempotent.  Undecryptable rows are counted in ``failed`` and left as-is
    so no data is destroyed.  Callers own the transaction so a dry-run can
    roll back after inspecting the counts.
    """
    stats = {
        "accounts_credential": 0,
        "accounts_profile": 0,
        "settings": 0,
        "redeem_codes": 0,
        "redeem_logs": 0,
        "dot_connectors": 0,
        "dot_tasks": 0,
        "dot_subscriptions": 0,
        "failed": 0,
    }
    if not credential_encryption_enabled():
        raise ValueError("credential encryption key is not configured")
    tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }

    if "accounts" in tables:
        cols = _table_columns(conn, "accounts")
        wanted = [name for name in ("id", "app", "credential", "profile") if name in cols]
        if "id" in wanted:
            rows = conn.execute(f"SELECT {', '.join(wanted)} FROM accounts").fetchall()
            for row in rows:
                record = dict(zip(wanted, row))
                aid = record["id"]
                app = str(record.get("app") or "")
                raw_cred = record.get("credential")
                if isinstance(raw_cred, (bytes, bytearray)):
                    try:
                        raw_cred = bytes(raw_cred).decode("utf-8")
                    except UnicodeDecodeError:
                        raw_cred = None
                if isinstance(raw_cred, str) and raw_cred:
                    updated = None
                    changed = False
                    failed = False
                    if is_encrypted(raw_cred):
                        new_cred, changed, failed = _rotate_enc_field(raw_cred)
                        if failed:
                            stats["failed"] += 1
                        elif changed:
                            raw_cred = new_cred
                            updated = raw_cred
                    if app == OPENAI_APP:
                        if not is_encrypted(raw_cred):
                            try:
                                parsed = json.loads(raw_cred)
                            except (TypeError, ValueError):
                                parsed = None
                            if isinstance(parsed, dict):
                                inner_changed = False
                                for field in ("official_key_v1", "official_oauth_v1"):
                                    token = parsed.get(field)
                                    if isinstance(token, str) and token:
                                        new_token, did_change, did_fail = _rotate_raw_vault_token(token)
                                        if did_fail:
                                            stats["failed"] += 1
                                        elif did_change:
                                            parsed[field] = new_token
                                            inner_changed = True
                                if inner_changed:
                                    updated = json.dumps(parsed, ensure_ascii=False)
                                    changed = True
                    elif not is_encrypted(raw_cred):
                        try:
                            parsed = json.loads(raw_cred)
                        except (TypeError, ValueError):
                            parsed = None
                        if isinstance(parsed, dict):
                            new_cred = encrypt_text(raw_cred)
                            if new_cred != raw_cred:
                                updated = new_cred
                                changed = True
                    if changed and updated is not None:
                        conn.execute(
                            "UPDATE accounts SET credential=? WHERE id=?",
                            (updated, aid),
                        )
                        stats["accounts_credential"] += 1

                raw_profile = record.get("profile")
                if isinstance(raw_profile, (bytes, bytearray)):
                    try:
                        raw_profile = bytes(raw_profile).decode("utf-8")
                    except UnicodeDecodeError:
                        raw_profile = None
                if isinstance(raw_profile, str) and raw_profile:
                    try:
                        profile = json.loads(raw_profile)
                    except (TypeError, ValueError):
                        profile = None
                    if isinstance(profile, dict):
                        profile_changed = False
                        if "proxy_url_enc" in profile:
                            new_value, did_change, did_fail = _rotate_enc_field(profile["proxy_url_enc"])
                            if did_fail:
                                stats["failed"] += 1
                            elif did_change:
                                profile["proxy_url_enc"] = new_value
                                profile_changed = True
                        elif profile.get("proxy_url") not in (None, ""):
                            value = profile["proxy_url"]
                            profile["proxy_url_enc"] = encrypt_text(
                                value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                            )
                            profile.pop("proxy_url", None)
                            profile_changed = True
                        if profile_changed:
                            conn.execute(
                                "UPDATE accounts SET profile=? WHERE id=?",
                                (json.dumps(profile, ensure_ascii=False), aid),
                            )
                            stats["accounts_profile"] += 1

    if "settings" in tables:
        cols = _table_columns(conn, "settings")
        if {"key", "value"} <= cols:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='schedule'"
            ).fetchone()
            if row is not None:
                raw = row[0]
                if isinstance(raw, (bytes, bytearray)):
                    try:
                        raw = bytes(raw).decode("utf-8")
                    except UnicodeDecodeError:
                        raw = None
                if isinstance(raw, str) and raw:
                    if is_encrypted(raw):
                        new_value, changed, failed = _rotate_enc_field(raw)
                        if failed:
                            stats["failed"] += 1
                        elif changed:
                            conn.execute(
                                "UPDATE settings SET value=? WHERE key='schedule'",
                                (new_value,),
                            )
                            stats["settings"] += 1
                    else:
                        try:
                            parsed = json.loads(raw)
                        except (TypeError, ValueError):
                            parsed = None
                        if isinstance(parsed, dict):
                            new_value = encrypt_text(raw)
                            if new_value != raw:
                                conn.execute(
                                    "UPDATE settings SET value=? WHERE key='schedule'",
                                    (new_value,),
                                )
                                stats["settings"] += 1

    if "redeem_codes" in tables:
        cols = _table_columns(conn, "redeem_codes")
        if {"id", "code", "code_hash"} <= cols:
            rows = conn.execute(
                "SELECT id, code, code_hash FROM redeem_codes"
            ).fetchall()
            for row in rows:
                code_id, raw, existing_hash = row[0], row[1], row[2]
                if isinstance(raw, (bytes, bytearray)):
                    try:
                        raw = bytes(raw).decode("utf-8")
                    except UnicodeDecodeError:
                        raw = None
                if not isinstance(raw, str) or not raw:
                    continue
                plain = None
                current = False
                if is_encrypted(raw):
                    token = raw[len(CREDENTIAL_ENC_PREFIX):].encode("ascii")
                    pairs = _credential_vault_pairs()
                    if not pairs:
                        stats["failed"] += 1
                        continue
                    try:
                        plain = pairs[0][1].decrypt(token).decode("utf-8")
                        current = True
                    except Exception:
                        for _value, vault in pairs[1:]:
                            try:
                                plain = vault.decrypt(token).decode("utf-8")
                                break
                            except Exception:
                                continue
                    if plain is None:
                        stats["failed"] += 1
                        continue
                else:
                    plain = raw
                new_code = raw if current else encrypt_text(plain)
                target_hash = redeem_code_hash(plain)
                if new_code != raw or existing_hash != target_hash:
                    try:
                        conn.execute(
                            "UPDATE redeem_codes SET code=?, code_hash=? WHERE id=?",
                            (new_code, target_hash, code_id),
                        )
                        stats["redeem_codes"] += 1
                    except sqlite3.IntegrityError:
                        stats["failed"] += 1

    if "redeem_logs" in tables:
        cols = _table_columns(conn, "redeem_logs")
        if {"id", "code"} <= cols:
            for row in conn.execute("SELECT id, code FROM redeem_logs").fetchall():
                log_id, raw = row[0], row[1]
                new_value, changed, failed = _rotate_enc_field(raw)
                if failed:
                    stats["failed"] += 1
                elif changed:
                    conn.execute(
                        "UPDATE redeem_logs SET code=? WHERE id=?",
                        (new_value, log_id),
                    )
                    stats["redeem_logs"] += 1

    if "dot_connectors" in tables:
        cols = _table_columns(conn, "dot_connectors")
        if {"account_id", "token_enc"} <= cols:
            for row in conn.execute(
                "SELECT account_id, token_enc FROM dot_connectors"
            ).fetchall():
                new_value, changed, failed = _rotate_raw_vault_token(row[1])
                if failed:
                    stats["failed"] += 1
                elif changed:
                    conn.execute(
                        "UPDATE dot_connectors SET token_enc=? WHERE account_id=?",
                        (new_value, row[0]),
                    )
                    stats["dot_connectors"] += 1

    if "dot_tasks" in tables:
        cols = _table_columns(conn, "dot_tasks")
        if {"id", "payload_enc", "result_enc"} <= cols:
            for row in conn.execute(
                "SELECT id, payload_enc, result_enc FROM dot_tasks"
            ).fetchall():
                task_id, payload, result = row[0], row[1], row[2]
                changed = False
                failed = False
                new_payload, did_change, did_fail = _rotate_raw_vault_token(payload)
                if did_fail:
                    failed = True
                elif did_change:
                    payload = new_payload
                    changed = True
                if result is not None:
                    new_result, did_change, did_fail = _rotate_raw_vault_token(result)
                    if did_fail:
                        failed = True
                    elif did_change:
                        result = new_result
                        changed = True
                if failed:
                    stats["failed"] += 1
                elif changed:
                    conn.execute(
                        "UPDATE dot_tasks SET payload_enc=?, result_enc=? WHERE id=?",
                        (payload, result, task_id),
                    )
                    stats["dot_tasks"] += 1

    if "dot_subscriptions" in tables:
        cols = _table_columns(conn, "dot_subscriptions")
        if {"id", "secret_enc", "old_secret_enc"} <= cols:
            for row in conn.execute(
                "SELECT id, secret_enc, old_secret_enc FROM dot_subscriptions"
            ).fetchall():
                sub_id, secret, old_secret = row[0], row[1], row[2]
                changed = False
                failed = False
                new_secret, did_change, did_fail = _rotate_raw_vault_token(secret)
                if did_fail:
                    failed = True
                elif did_change:
                    secret = new_secret
                    changed = True
                if old_secret:
                    new_old, did_change, did_fail = _rotate_raw_vault_token(old_secret)
                    if did_fail:
                        failed = True
                    elif did_change:
                        old_secret = new_old
                        changed = True
                if failed:
                    stats["failed"] += 1
                elif changed:
                    conn.execute(
                        "UPDATE dot_subscriptions SET secret_enc=?, old_secret_enc=? WHERE id=?",
                        (secret, old_secret, sub_id),
                    )
                    stats["dot_subscriptions"] += 1

    return stats


def _backfill_user_last_active(conn: sqlite3.Connection) -> None:
    """One-time best-effort backfill of users.last_active_at from existing history."""
    missing = [
        int(r[0])
        for r in conn.execute(
            "SELECT id FROM users WHERE last_active_at IS NULL OR last_active_at = ''"
        ).fetchall()
    ]
    if not missing:
        return
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    best: dict[int, str] = {}

    def _merge(uid: int, stamp: str) -> None:
        text = str(stamp or "").strip()
        if text and text > best.get(uid, ""):
            best[uid] = text

    if "sessions" in tables:
        sess_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        seen_expr = "MAX(last_seen_at) AS max_seen" if "last_seen_at" in sess_cols else "NULL AS max_seen"
        for r in conn.execute(
            f"SELECT user_id, {seen_expr}, MAX(created_at) AS max_created FROM sessions GROUP BY user_id"
        ).fetchall():
            uid = int(r["user_id"])
            _merge(uid, ts_to_cn_str(r["max_seen"]))
            _merge(uid, str(r["max_created"] or ""))
    if "gateway_usage_logs" in tables:
        for r in conn.execute(
            "SELECT user_id, MAX(created_at) AS max_at FROM gateway_usage_logs WHERE user_id IS NOT NULL GROUP BY user_id"
        ).fetchall():
            _merge(int(r["user_id"]), str(r["max_at"] or ""))
    if "gateway_keys" in tables:
        for r in conn.execute(
            "SELECT user_id, MAX(last_used_at) AS max_at FROM gateway_keys WHERE last_used_at IS NOT NULL GROUP BY user_id"
        ).fetchall():
            _merge(int(r["user_id"]), str(r["max_at"] or ""))
    if "audit_logs" in tables:
        for r in conn.execute(
            "SELECT user_id, MAX(created_at) AS max_at FROM audit_logs WHERE user_id IS NOT NULL GROUP BY user_id"
        ).fetchall():
            _merge(int(r["user_id"]), str(r["max_at"] or ""))

    updates = [(best[uid], uid) for uid in missing if best.get(uid)]
    if updates:
        conn.executemany(
            "UPDATE users SET last_active_at = ? WHERE id = ? AND (last_active_at IS NULL OR last_active_at = '')",
            updates,
        )


def init_db() -> None:
    if pg.configured():
        probe = health_probe(10)
        if not probe["ok"] or probe["missing_tables"] or probe["version"] != SCHEMA_VERSION:
            raise RuntimeError("PostgreSQL schema unavailable or incompatible")
        with db() as conn:
            from . import wallet_journal
            wallet_journal.ensure(conn)
            _init_auth_holds(conn)
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except OSError:
        pass
    with db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app TEXT NOT NULL,
                name TEXT NOT NULL,
                credential TEXT NOT NULL,
                profile TEXT NOT NULL DEFAULT '{}',
                enabled_checkin INTEGER NOT NULL DEFAULT 1,
                enabled_test INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(app, name)
            );

            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                trigger TEXT NOT NULL,
                status TEXT NOT NULL,
                result TEXT NOT NULL,
                message TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '{}',
                duration_ms INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                archive_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_runs_account_kind
                ON runs(account_id, kind, id DESC);
            CREATE INDEX IF NOT EXISTS idx_runs_account_recent ON runs(account_id, id DESC);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings_history (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id       INTEGER,
                actor          TEXT    NOT NULL DEFAULT '',
                action         TEXT    NOT NULL DEFAULT 'update',
                rollback_of    INTEGER,
                changed_fields TEXT    NOT NULL DEFAULT '[]',
                snapshot       TEXT    NOT NULL DEFAULT '{}',
                created_at     TEXT    NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_settings_history_time
                ON settings_history(id DESC);

            CREATE TABLE IF NOT EXISTS health_cache (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS schedule_marks (
                account_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                day TEXT NOT NULL,
                slot TEXT NOT NULL,
                PRIMARY KEY(account_id, kind, day, slot)
            );

            CREATE TABLE IF NOT EXISTS cooldowns (
                account_id INTEGER PRIMARY KEY,
                until_ts REAL NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS model_backoff (
                account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                result TEXT NOT NULL,
                reason TEXT NOT NULL,
                until_ts REAL NOT NULL,
                failures INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS official_oauth_refresh_locks (
                account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                owner TEXT NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_variant_backoff (
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                model TEXT NOT NULL,
                result TEXT NOT NULL,
                reason TEXT NOT NULL,
                until_ts REAL NOT NULL,
                failures INTEGER NOT NULL,
                PRIMARY KEY(account_id, model)
            );

            CREATE TABLE IF NOT EXISTS chats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                model TEXT NOT NULL DEFAULT '',
                prompt TEXT NOT NULL DEFAULT '',
                response TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'success',
                error TEXT NOT NULL DEFAULT '',
                duration_ms INTEGER NOT NULL DEFAULT 0,
                tokens INTEGER NOT NULL DEFAULT 0,
                credits REAL,
                created_at TEXT NOT NULL,
                archive_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_chats_account
                ON chats(account_id, id DESC);

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'viewer',
                permissions TEXT NOT NULL DEFAULT '[]',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                last_seen_at INTEGER,
                device_label TEXT NOT NULL DEFAULT '',
                ip_masked TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_sessions_user
                ON sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_expires
                ON sessions(expires_at);

            CREATE TABLE IF NOT EXISTS request_limits (
                bucket TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                until_ts INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_request_limits_until ON request_limits(until_ts);

            CREATE TABLE IF NOT EXISTS email_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                code TEXT NOT NULL,
                purpose TEXT NOT NULL DEFAULT 'register',
                expires_at INTEGER NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_email_codes_lookup
                ON email_codes(email, purpose, id DESC);
            """
        )
        if "rules" not in {row["name"] for row in conn.execute("PRAGMA table_info(accounts)")}:
            conn.execute("ALTER TABLE accounts ADD COLUMN rules TEXT NOT NULL DEFAULT '{}'")
        if "pending_by" not in {r["name"] for r in conn.execute("PRAGMA table_info(accounts)")}:
            conn.execute("ALTER TABLE accounts ADD COLUMN pending_by INTEGER")
        from . import sharing
        sharing.init(conn)
        user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "content_audit" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN content_audit TEXT NOT NULL DEFAULT 'off'")
        if "avatar" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN avatar TEXT NOT NULL DEFAULT ''")
        if "email" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        if "balance_od" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN balance_od REAL NOT NULL DEFAULT 0")
        if "last_active_at" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN last_active_at TEXT NOT NULL DEFAULT ''")
        session_cols = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
        if "last_seen_at" not in session_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN last_seen_at INTEGER")
        if "device_label" not in session_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN device_label TEXT NOT NULL DEFAULT ''")
        if "ip_masked" not in session_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN ip_masked TEXT NOT NULL DEFAULT ''")
        _backfill_user_last_active(conn)
        if conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('prompt_v2', 'true')").rowcount:
            row = conn.execute("SELECT value FROM settings WHERE key='schedule'").fetchone()
            settings = parse_settings_value(row["value"]) if row else {}
            if isinstance(settings, dict) and settings.get("chat_prompt") == OLD_DEFAULT_PROMPT:
                settings["chat_prompt"] = DEFAULT_PROMPT
                conn.execute("UPDATE settings SET value=? WHERE key='schedule'", (dump_settings_value(settings),))
            for account in conn.execute("SELECT id, rules FROM accounts").fetchall():
                rules = _json_loads(account["rules"], {})
                if isinstance(rules.get("test"), dict) and rules["test"].get("prompt") == OLD_DEFAULT_PROMPT:
                    rules["test"]["prompt"] = DEFAULT_PROMPT
                    conn.execute("UPDATE accounts SET rules=? WHERE id=?",
                                 (json.dumps(rules, ensure_ascii=False), account["id"]))
        conn.execute("""UPDATE runs SET kind = 'compact' WHERE kind = 'chat'
                        AND CASE WHEN json_valid(details) THEN json_extract(details, '$.mode') = 'compact' ELSE 0 END""")
        conn.execute("""UPDATE runs SET kind = 'test' WHERE kind = 'chat' AND
                        (result = 'COOLDOWN' OR status = 'info' OR
                         CASE WHEN json_valid(details) THEN json_extract(details, '$.attempts') = 0 ELSE 0 END)""")
    with db() as conn:
        # Older OpenAI panel streams omitted the request event. Only repair
        # successful manual dialogues with an actual reply, never status probes.
        conn.execute('''UPDATE runs SET kind='chat' WHERE kind='test' AND status='success'
                     AND "trigger"='manual' AND account_id IN (SELECT id FROM accounts WHERE app='openai')
                     AND CASE WHEN json_valid(details) THEN
                         json_extract(details,'$.mode')='regular'
                         AND length(trim(json_extract(details,'$.response'))) > 0
                         AND json_extract(details,'$.model') IS NOT NULL
                         AND json_extract(details,'$.metrics.requests')=0 ELSE 0 END''')
        from . import dot_bridge
        dot_bridge.ensure_schema(conn)
        _init_auth_holds(conn)
        history.migrate(conn)
        migrate_encrypt_secrets(conn)
        current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current_version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


def health_probe(timeout_sec: float = HEALTH_DB_TIMEOUT_SEC) -> dict[str, Any]:
    """Read-only DB health probe: no writes, short timeout, always closes conn."""
    result: dict[str, Any] = {
        "ok": False,
        "version": 0,
        "missing_tables": list(HEALTH_REQUIRED_TABLES),
        "detail": "db_unavailable",
    }
    conn: sqlite3.Connection | None = None
    try:
        timeout = max(0.05, float(timeout_sec))
        if pg.configured():
            conn = read_only(timeout)
            result["version"] = conn.execute("SELECT version FROM odai_schema").fetchone()[0]
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = (*HEALTH_REQUIRED_TABLES, "odai_log_index", "hosting", "hosting_ledger", "kv",
                        "settlement_audit", "room_heal_audit", "gateway_usage_logs", "gateway_keys")
            missing = [t for t in required if t not in names]
            result.update(ok=not missing, missing_tables=missing, detail="missing_tables" if missing else None)
            return result
        uri = Path(DB_PATH).resolve().as_uri() + "?mode=ro"
        conn = sqlite_connect(uri, uri=True, timeout=timeout)
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute("SELECT 1").fetchone()
        if row is None or row[0] != 1:
            return result
        version_row = conn.execute("PRAGMA user_version").fetchone()
        version = int(version_row[0]) if version_row else 0
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        result.update(
            ok=True,
            version=version,
            missing_tables=[name for name in HEALTH_REQUIRED_TABLES if name not in tables],
            detail=None,
        )
    except Exception:
        return result
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return result


def _json_loads(text: str | None, fallback: Any) -> Any:
    if not text:
        return fallback
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


def row_to_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **history.unpack(row),
        "id": row["id"],
        "account_id": row["account_id"],
        "kind": row["kind"],
        "trigger": row["trigger"],
        "status": row["status"],
        "result": row["result"],
        "message": row["message"],
        "details": _json_loads(row["details"], {}),
        "duration_ms": row["duration_ms"],
        "created_at": row["created_at"],
    }


def _latest_run(conn: sqlite3.Connection, account_id: int, kind: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM runs WHERE account_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (account_id, kind),
    ).fetchone()
    return row_to_run(row) if row else None


def _token_hint(credential: dict[str, Any]) -> str:
    token = (
        credential.get("api_key")
        or credential.get("accessToken")
        or credential.get("token")
        or credential.get("access_token")
        or credential.get("access_key_id")
        or credential.get("cookie")
        or ""
    )
    if isinstance(token, str) and token:
        tail = token[-4:] if len(token) > 4 else ""
        return "尾号 ••••" + tail
    return "已保存"


def relay_has_session(app: str, credential: dict[str, Any]) -> bool:
    if app == OPENAI_APP:
        return False
    if app in NEWAPI_FAMILY_APPS:
        return bool(credential.get("cookie") or credential.get("token"))
    if app == "voapi":
        return bool(credential.get("token") or credential.get("access_token"))
    if app == "sub2api":
        return bool(credential.get("access_token"))
    return True


def _public_relay_keys(credential: dict[str, Any]) -> list[dict[str, Any]]:
    raw_keys = credential.get("relay_keys")
    if not isinstance(raw_keys, list):
        return []
    bound_ids = {str(item) for item in (credential.get("bound_key_ids") or [])}
    active_id = str(credential.get("active_key_id") or "")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw_keys):
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        if not key:
            continue
        kid = str(item.get("id") or index)
        tail = key[-4:] if len(key) > 4 else ""
        out.append(
            {
                "id": kid,
                "name": str(item.get("name") or item.get("group") or f"Key {index + 1}")[:60],
                "hint": "尾号 ••••" + tail if tail else "已保存",
                "group": item.get("group") if isinstance(item.get("group"), str) else "",
                "platform": item.get("platform") or "",
                "multiplier": item.get("multiplier"),
                "bound": kid in bound_ids,
                "active": kid == active_id,
            }
        )
    return out


def _load_account_related(conn: sqlite3.Connection, rows) -> dict[int, dict[str, Any]]:
    """Batch-load per-account relations used by ``row_to_account``."""
    ids = [int(row["id"]) for row in rows]
    related: dict[int, dict[str, Any]] = {
        aid: {
            "latest_test": None,
            "latest_checkin": None,
            "cooldown": None,
            "latest_chat_row": None,
            "variant_holds": [],
            "variant_models": {},
            "model_backoff_row": None,
        }
        for aid in ids
    }
    if not ids:
        return related
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        placeholders = ",".join("?" for _ in chunk)
        if getattr(conn, "postgres", False):
            latest = conn.execute("""
                SELECT r.* FROM unnest(?::bigint[]) AS a(aid)
                CROSS JOIN (VALUES ('test'), ('checkin')) AS k(kind)
                CROSS JOIN LATERAL (
                    SELECT * FROM runs WHERE account_id=a.aid AND kind=k.kind
                    ORDER BY id DESC LIMIT 1
                ) r""", (chunk,))
        else:
            latest = conn.execute(
                f"""SELECT * FROM (
                        SELECT r.*, ROW_NUMBER() OVER (
                            PARTITION BY r.account_id, r.kind ORDER BY r.id DESC
                        ) AS _rn
                          FROM runs r
                         WHERE r.account_id IN ({placeholders})
                           AND r.kind IN ('test', 'checkin')
                    ) WHERE _rn = 1""",
                chunk,
            )
        for row in latest:
            aid = int(row["account_id"])
            key = "latest_test" if row["kind"] == "test" else "latest_checkin"
            if aid in related:
                related[aid][key] = row_to_run(row)
        try:
            for row in conn.execute(
                f"SELECT account_id, until_ts, reason FROM cooldowns WHERE account_id IN ({placeholders})",
                chunk,
            ):
                aid = int(row["account_id"])
                if aid in related:
                    related[aid]["cooldown"] = dict(row)
        except sqlite3.Error:
            pass
        try:
            if getattr(conn, "postgres", False):
                chats = conn.execute("""
                    SELECT c.* FROM unnest(?::bigint[]) AS a(aid)
                    CROSS JOIN LATERAL (
                        SELECT * FROM chats WHERE account_id=a.aid ORDER BY id DESC LIMIT 1
                    ) c""", (chunk,))
            else:
                chats = conn.execute(
                    f"""SELECT * FROM (
                            SELECT c.*, ROW_NUMBER() OVER (
                                PARTITION BY account_id ORDER BY id DESC
                            ) AS _rn
                              FROM chats c
                             WHERE account_id IN ({placeholders})
                        ) WHERE _rn = 1""",
                    chunk,
                )
            for row in chats:
                aid = int(row["account_id"])
                if aid in related:
                    related[aid]["latest_chat_row"] = row
        except sqlite3.Error:
            pass
        try:
            for row in conn.execute(
                f"""SELECT account_id, model, result, until_ts, reason
                      FROM model_variant_backoff
                     WHERE account_id IN ({placeholders}) AND until_ts > ?""",
                [*chunk, time.time()],
            ):
                aid = int(row["account_id"])
                if aid in related:
                    related[aid]["variant_holds"].append(dict(row))
                    related[aid]["variant_models"][row["model"]] = dict(row)
        except sqlite3.Error:
            pass
        try:
            for row in conn.execute(
                f"""SELECT account_id, result, reason, until_ts
                      FROM model_backoff
                     WHERE account_id IN ({placeholders}) AND until_ts > ?""",
                [*chunk, time.time()],
            ):
                aid = int(row["account_id"])
                if aid in related:
                    related[aid]["model_backoff_row"] = {
                        "result": row["result"],
                        "reason": row["reason"],
                        "until_ts": row["until_ts"],
                    }
        except sqlite3.Error:
            pass
    return related


def row_to_account(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    related: dict[str, Any] | None = None,
) -> dict[str, Any]:
    credential = parse_credential(row["credential"])
    profile = parse_profile(row["profile"])
    profile.pop("proxy_url", None)
    keys = _public_relay_keys(credential)
    bound_keys = [item for item in keys if item.get("bound")]
    key_multipliers = sorted({float(item["multiplier"]) for item in bound_keys
                              if isinstance(item.get("multiplier"), (int, float))
                              and not isinstance(item.get("multiplier"), bool)})
    key_bound = (bool(credential.get("official_key_v1")) or bool(credential.get("official_oauth_v1"))
                 if row["app"] == OPENAI_APP
                 else bool(credential.get("api_key")) or bool(bound_keys))
    if not keys and key_bound:
        fallback_multiplier = credential.get("key_multiplier")
        if isinstance(fallback_multiplier, (int, float)) and not isinstance(fallback_multiplier, bool):
            key_multipliers = [float(fallback_multiplier)]
    effective_multiplier = key_multipliers[0] if key_multipliers else credential.get("key_multiplier")
    if related is None:
        latest_test = _latest_run(conn, row["id"], "test")
        latest_checkin = _latest_run(conn, row["id"], "checkin")
    else:
        latest_test = related.get("latest_test")
        latest_checkin = related.get("latest_checkin")
    account = {
        "id": row["id"],
        "pending": row["pending_by"] is not None,
        "app": row["app"],
        "name": row["name"],
        "profile": profile,
        "credential_hint": _token_hint(credential),
        "rules": _json_loads(row["rules"], {}),
        "key_bound": key_bound,
        "key_sync_error": credential.get("key_sync_error") or "",
        "key_multiplier": effective_multiplier,
        "key_multipliers": key_multipliers,
        "bound_key_count": len(bound_keys) if bound_keys else (1 if key_bound else 0),
        "checkin_supported": relay_has_session(row["app"], credential),
        "keys": keys,
        "enabled_checkin": bool(row["enabled_checkin"]),
        "enabled_test": bool(row["enabled_test"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "latest_test": latest_test,
        "latest_checkin": latest_checkin,
    }
    latest = account["latest_checkin"]
    account["checked_today"] = bool(
        latest
        and str(latest.get("created_at", "")).startswith(today_str())
        and latest.get("status") in ("success", "already")
    )
    if related is None:
        try:
            cd = conn.execute(
                "SELECT until_ts, reason FROM cooldowns WHERE account_id = ?", (row["id"],)
            ).fetchone()
        except sqlite3.Error:
            cd = None
        cd = dict(cd) if cd else None
    else:
        cd = related.get("cooldown")
    if cd and float(cd["until_ts"]) > time.time():
        account["cooldown_until"] = float(cd["until_ts"])
        account["cooldown_reason"] = cd["reason"]
    else:
        account["cooldown_until"] = None
        account["cooldown_reason"] = ""
    if related is None:
        try:
            chat_row = conn.execute(
                "SELECT * FROM chats WHERE account_id = ? ORDER BY id DESC LIMIT 1", (row["id"],)
            ).fetchone()
        except sqlite3.Error:
            chat_row = None
    else:
        chat_row = related.get("latest_chat_row")
    account["latest_chat"] = row_to_chat(chat_row) if chat_row else None
    if related is None:
        model_cooldowns = active_model_holds(row["id"], conn)
        backoff = (model_backoff(row["id"], str(account["profile"].get("selected_model") or ""), conn=conn)
                   if row["app"] in ("qoder", "qoder_global") else None)
    else:
        labels = {"RATE_LIMITED": "上游限流", "NO_ENTITLEMENT": "上游额度或权益不足",
                  "QUEUED": "上游排队"}
        model_cooldowns = {
            hold["model"]: dict(
                until=hold["until_ts"],
                reason=labels.get(hold["result"], "模型冷却"),
            )
            for hold in related.get("variant_holds") or []
        }
        backoff = None
        if row["app"] in ("qoder", "qoder_global"):
            backoff = related.get("model_backoff_row")
            if backoff is None:
                selected = str(account["profile"].get("selected_model") or "")
                if selected:
                    variant = (related.get("variant_models") or {}).get(selected)
                    if variant is not None:
                        backoff = {
                            "result": variant["result"],
                            "reason": variant["reason"],
                            "until_ts": variant["until_ts"],
                        }
    account["model_cooldowns"] = model_cooldowns
    if row["app"] in ("qoder", "qoder_global"):
        account["model_backoff"] = backoff
    return account


def _has_review_table(conn):
    return getattr(conn, "postgres", False) or conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosting_accounts'"
    ).fetchone() is not None


def group_assignable_ids(conn, ids, *, lock=False):
    """Check lifecycle, independent of transient quota, health and owner pauses."""
    ids = sorted(set(map(int, ids)))
    if ids and lock and getattr(conn, "postgres", False):
        pg.lock_scope(conn, *(("host", aid) for aid in ids))
    has_state = _has_review_table(conn)
    state_table = "hosting_accounts" if has_state else "(SELECT NULL AS aid, NULL AS state WHERE 0)"
    allowed = set()
    for start in range(0, len(ids), 400):
        chunk = ids[start:start+400]
        marks = ",".join("?" for _ in chunk)
        allowed.update(r[0] for r in conn.execute(f"""
            SELECT a.id FROM accounts a
            LEFT JOIN hosting h ON h.aid=a.id
            LEFT JOIN {state_table} ha ON ha.aid=a.id
            WHERE a.id IN ({marks}) AND a.pending_by IS NULL
              AND NOT EXISTS (SELECT 1 FROM hosting_drafts d WHERE d.aid=a.id)
              AND (ha.state IN ('active','paused','suspended','degraded')
                   OR (ha.aid IS NULL AND (coalesce(h.shared,0)=0 OR h.percent>0)))
            """, chunk))
    return allowed


def list_accounts(*, reviewer=False, applicant=None) -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM accounts WHERE pending_by IS NULL OR (?=1 AND id NOT IN (SELECT aid FROM hosting_drafts)) OR pending_by=? ORDER BY id ASC", (reviewer, applicant)).fetchall()
        related = _load_account_related(conn, rows)
        return [row_to_account(conn, row, related=related.get(int(row["id"]))) for row in rows]


def account_subset(ids: list[int]) -> list[dict[str, Any]]:
    """Admin overview only. Preserve requested order and exclude unfinished drafts."""
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    with db() as conn:
        rows = conn.execute(f"""SELECT * FROM accounts WHERE id IN ({marks})
                                AND NOT EXISTS (SELECT 1 FROM hosting_drafts WHERE aid=accounts.id)""",
                            ids).fetchall()
        related = _load_account_related(conn, rows)
        by_id = {r["id"]: r for r in rows}
        return [row_to_account(conn, by_id[aid], related=related[aid]) for aid in ids if aid in by_id]


def get_account(account_id: int) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            return None
        return row_to_account(conn, row)


def get_account_secret(account_id: int) -> dict[str, Any] | None:
    """内部使用：包含凭据，禁止直接返回给 API。"""
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            return None
        credential = parse_credential(row["credential"])
        internal = {}
        if row["app"] == OPENAI_APP:
            stored = credential
            credential = _official_runtime_credentials(stored)
            # Use the same database row as the decrypted credential, not a later lookup.
            if credential.get("api_key") or (
                credential.get("auth_mode") == "chatgpt_oauth" and credential.get("access_token")
            ):
                internal["_official_revision"] = _official_credential_revision(stored)
                cid = _official_oauth_id(stored)
                if cid:
                    internal["_official_credential_id"] = cid
        profile = parse_profile(row["profile"])
        return {
            "id": row["id"],
            "app": row["app"],
            "name": row["name"],
            "credential": credential,
            "pending_by": row["pending_by"],
            "profile": profile,
            "rules": _json_loads(row["rules"], {}),
            "enabled_checkin": bool(row["enabled_checkin"]),
            "enabled_test": bool(row["enabled_test"]),
            **internal,
        }


def review_log(conn, actor, action, aid, name, app, owner):
    from . import history
    frozen = history.audit(conn, actor["id"], "account", aid)
    frozen["target_name"] = name
    label = {"draft":"暂存", "submit":"提交", "approve":"通过", "reject":"驳回", "delete":"删除"}.get(action,action)
    conn.execute("""INSERT INTO audit_logs(user_id,username,category,action,target_type,target_id,
        summary,details_json,ip,created_at,archive_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (actor["id"],actor["username"],"mutate","account."+action,"account",str(aid),
         f"{label}账户申请 · {app} · {name}",json.dumps({"app":app,"applicant_id":owner}),"",now_str(),json.dumps(frozen)))


def review_account(aid, actor, approve, reason=None):
    if actor.get("role") != "superadmin":
        raise PermissionError
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if getattr(conn, "postgres", False):
            pg.lock_scope(conn, ("host", aid))
        row = conn.execute("SELECT * FROM accounts WHERE id=? AND pending_by IS NOT NULL",(aid,)).fetchone()
        if not row:
            return False
        from . import sharing
        sharing.apply_review_decision(conn,row,actor,approve,reason)
        return True


def create_account(
    app: str, name: str, credential: dict[str, Any], profile: dict[str, Any], *, applicant=None
) -> int:
    ts = now_str()
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO accounts(app, name, credential, profile, created_at, updated_at, pending_by, enabled_checkin, enabled_test) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                app,
                name,
                _stored_credentials(app, credential),
                dump_profile(profile),
                ts,
                ts,
                applicant["id"] if applicant else None,
                int(app != OPENAI_APP), 1,
            ),
        )
        from . import sharing
        sharing.admit(conn,cur.lastrowid,app,credential,profile,applicant)
        if applicant:
            review_log(conn,applicant,"draft",cur.lastrowid,name,app,applicant["id"])
        return int(cur.lastrowid)


def update_account(
    account_id: int,
    *,
    name: str | None = None,
    credential: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
    enabled_checkin: bool | None = None,
    enabled_test: bool | None = None,
    rules: dict[str, Any] | None = None,
) -> None:
    fields: list[str] = []
    values: list[Any] = []
    if rules is not None:
        fields.append("rules = ?")
        values.append(json.dumps(rules, ensure_ascii=False))
    if name is not None:
        fields.append("name = ?")
        values.append(name)
    if profile is not None:
        if credential is not None and isinstance(profile, dict):
            profile = {key: value for key, value in profile.items()
                       if key not in ("official_reauth_required", "official_reauth_reason",
                                      "official_reauth_failed_at")}
        fields.append("profile = ?")
        values.append(dump_profile(profile))
    if enabled_checkin is not None:
        fields.append("enabled_checkin = ?")
        values.append(1 if enabled_checkin else 0)
    if enabled_test is not None:
        fields.append("enabled_test = ?")
        values.append(1 if enabled_test else 0)
    if not fields and credential is None:
        return
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if credential is not None:
            row = conn.execute("SELECT app, profile FROM accounts WHERE id=?", (account_id,)).fetchone()
            if not row:
                return
            existing_profile = parse_profile(row["profile"])
            from . import sharing
            sharing.index_identity(conn,account_id,row["app"],credential,profile or existing_profile)
            fields.append("credential = ?")
            values.append(_stored_credentials(row["app"], credential))
            if profile is None and row["app"] == OPENAI_APP:
                saved_profile = existing_profile
                if any(
                    key in saved_profile for key in ("official_reauth_required", "official_reauth_reason",
                                                    "official_reauth_failed_at")
                ):
                    for key in ("official_reauth_required", "official_reauth_reason", "official_reauth_failed_at"):
                        saved_profile.pop(key, None)
                    fields.append("profile = ?")
                    values.append(dump_profile(saved_profile))
        fields.append("updated_at = ?")
        values.extend((now_str(), account_id))
        conn.execute(f"UPDATE accounts SET {', '.join(fields)} WHERE id = ?", values)
        if credential is not None:
            conn.execute("DELETE FROM model_backoff WHERE account_id=? AND result IN ('AUTH_EXPIRED','NO_ENTITLEMENT','FORBIDDEN')", (account_id,))
            conn.execute("DELETE FROM model_variant_backoff WHERE account_id=? AND result IN ('AUTH_EXPIRED','NO_ENTITLEMENT','FORBIDDEN')", (account_id,))
            if row["app"] == OPENAI_APP:
                _clear_reauth_cooldown(conn, account_id)


def delete_account(account_id: int, *, actor: dict[str, Any] | None = None,
                   pending_only: bool = False) -> bool:
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = None
        if actor is not None or pending_only:
            sql = "SELECT * FROM accounts WHERE id=?"
            if pending_only:
                sql += " AND pending_by IS NOT NULL"
            row = conn.execute(sql, (account_id,)).fetchone()
            if not row:
                return False
        if actor is not None and row is not None:
            review_log(conn, actor, "delete", account_id, row["name"], row["app"], row["pending_by"])
        cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        deleted = cur.rowcount > 0
    if deleted:
        prune_test_images(account_id)
    return deleted


def test_image_path(account_id, run_id):
    return DATA_DIR / "test-images" / str(int(account_id)) / f"{int(run_id)}.png"


def prune_test_images(account_id):
    directory = test_image_path(account_id, 0).parent
    if not directory.is_dir():
        return
    # List first so concurrent, later inserts cannot be mistaken for expired images.
    files = list(directory.glob("*.png"))
    with db() as conn:
        keep = {str(row[0]) for row in conn.execute(
            "SELECT id FROM runs WHERE account_id=? AND kind IN ('chat','image') "
            "AND EXISTS(SELECT 1 FROM accounts WHERE id=?) ORDER BY id DESC LIMIT 60",
            (account_id, account_id))}
    for file in files:
        if file.stem.isdigit() and file.stem not in keep:
            file.unlink(missing_ok=True)


def insert_run(
    account_id: int,
    kind: str,
    trigger: str,
    status: str,
    result: str,
    message: str,
    details: dict[str, Any],
    duration_ms: int,
    *, image_png: bytes | None = None,
) -> dict[str, Any]:
    created_at = now_str()
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO runs(account_id, kind, trigger, status, result, message, details, "
            "duration_ms, created_at, archive_json) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                account_id,
                kind,
                trigger,
                status,
                result,
                message,
                json.dumps(details or {}, ensure_ascii=False),
                max(0, int(duration_ms)),
                created_at, history.encode(history.account(conn,account_id)),
            ),
        )
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (cur.lastrowid,)).fetchone()
        result_row = row_to_run(row)
        if kind == "chat":
            if status == "failed" and auth_failure(result, message, details):
                _hold_auth(conn, account_id)
            elif status == "success":
                # An older in-flight test cannot clear a newer authentication failure.
                started = time.time() - max(0, int(duration_ms))/1000
                conn.execute("DELETE FROM chat_auth_holds WHERE account_id=? AND since <= ?", (account_id, started))
            result_row["auth_paused"] = account_id in auth_holds(conn)
            result_row["dispatch_paused"] = dispatch_paused(conn, account_id)
    if kind in ("chat", "image"):
        try:
            if image_png and kind == "image" and status == "success":
                path = test_image_path(account_id, result_row["id"])
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                tmp = path.with_suffix(".part")
                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                    if hasattr(os, "O_NOFOLLOW"):
                        flags |= os.O_NOFOLLOW
                    fd = os.open(str(tmp), flags, 0o600)
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(image_png)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, path)
                finally:
                    tmp.unlink(missing_ok=True)
            prune_test_images(account_id)
        except (OSError, sqlite3.Error):
            import logging
            logging.getLogger(__name__).exception("Preview storage failed for run %s", result_row["id"])
    return result_row


def _visible_account_ids(user: dict[str, Any] | None) -> set[int] | None:
    """Accounts a non-superadmin may access; ``None`` means all for superadmins."""
    if not user:
        return set()
    if user.get("role") == "superadmin":
        return None
    uid = user.get("id")
    if uid is None:
        return set()
    visible: set[int] = set()
    with db() as conn:
        try:
            tables = {
                str(row[0]) for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('hosting', 'hosting_accounts')"
                )
            }
        except sqlite3.Error:
            tables = set()
        for table in ("hosting", "hosting_accounts"):
            if table not in tables:
                continue
            try:
                rows = conn.execute(
                    f"SELECT aid FROM {table} WHERE owner = ?", (uid,)
                ).fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                if row[0] is not None:
                    try:
                        visible.add(int(row[0]))
                    except (TypeError, ValueError):
                        continue
        try:
            rows = conn.execute(
                "SELECT id FROM accounts WHERE pending_by = ?", (uid,)
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            if row[0] is not None:
                try:
                    visible.add(int(row[0]))
                except (TypeError, ValueError):
                    continue
    return visible


def list_runs(
    account_id: int | None = None,
    limit: int = 30,
    *,
    account_ids: set[int] | list[int] | tuple[int, ...] | None = None,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 200))
    if account_ids is not None:
        allowed = {int(aid) for aid in account_ids}
        if account_id is not None:
            allowed &= {int(account_id)}
        if not allowed:
            return []
        placeholders = ",".join("?" for _ in allowed)
        with db() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs WHERE account_id IN ({placeholders}) "
                "ORDER BY id DESC LIMIT ?",
                (*sorted(allowed), limit),
            ).fetchall()
            return [row_to_run(row) for row in rows]
    with db() as conn:
        if account_id is not None:
            rows = conn.execute(
                "SELECT * FROM runs WHERE account_id = ? ORDER BY id DESC LIMIT ?",
                (account_id, limit),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [row_to_run(row) for row in rows]


def _schedule_filter(conn):
    clauses = """id NOT IN (SELECT aid FROM hosting WHERE stopped=1 OR paused=1)
                 AND id NOT IN (SELECT aid FROM hosting_drafts)"""
    if _has_review_table(conn):
        clauses += " AND id NOT IN (SELECT aid FROM hosting_accounts WHERE state NOT IN ('active','degraded'))"
    return clauses


def can_run_scheduled(aid: int) -> bool:
    with db() as conn:
        return conn.execute(f"""SELECT 1 FROM accounts WHERE id=? AND pending_by IS NULL
                                AND {_schedule_filter(conn)}""", (aid,)).fetchone() is not None


def account_ids_for_kind(kind: str) -> list[int]:
    column = "enabled_checkin" if kind == "checkin" else "enabled_test"
    with db() as conn:
        rows = conn.execute(
            f"SELECT id FROM accounts WHERE pending_by IS NULL AND {_schedule_filter(conn)} AND {column} = 1 ORDER BY id ASC"
        ).fetchall()
        return [int(row["id"]) for row in rows]


def scheduling_accounts() -> list[dict[str, Any]]:
    with db() as conn:
        # relay_has_session only needs the credential for these login modes.
        relays = (*NEWAPI_FAMILY_APPS, "voapi", "sub2api")
        marks = ",".join("?" for _ in relays)
        rows = conn.execute(f"""SELECT id, app, profile, enabled_test, enabled_checkin, rules,
                                     CASE WHEN app IN ({marks}) THEN credential END AS credential
                              FROM accounts WHERE pending_by IS NULL
                              AND {_schedule_filter(conn)}
                              ORDER BY id""", relays)
        out = []
        for row in rows:
            item = dict(row)
            raw = item.pop("credential")
            credential = parse_credential(raw) if raw is not None else {}
            out.append({
                **item,
                "profile": {k:v for k,v in parse_profile(item["profile"]).items()
                            if k in ("selected_model", "official_auth_mode")},
                "rules": _json_loads(item["rules"], {}),
                "checkin_supported": relay_has_session(item["app"], credential),
            })
        return out


def status_revision(conn, ids, paused, held, admin):
    """Hash only the current visible rows, including corrections and suspension state."""
    import hashlib
    if not getattr(conn, "postgres", False):
        return None
    rows = conn.execute("""
        SELECT a.aid, string_agg(r.version, ',' ORDER BY r.id DESC)
        FROM unnest(?::bigint[]) AS a(aid)
        LEFT JOIN LATERAL (
            SELECT id, id::text || '/' || xmin::text AS version
            FROM runs WHERE account_id=a.aid AND kind IN ('chat','image')
            ORDER BY id DESC LIMIT 60
        ) r ON true GROUP BY a.aid ORDER BY a.aid""", (ids,))
    state = [(aid, versions, paused[aid], aid in held) for aid, versions in rows]
    return hashlib.sha256(repr((admin, state)).encode()).hexdigest()[:32]


def recent_runs(account_ids: list[int], limit: int = 60, *, status_only=False) -> dict[int, list[dict[str, Any]]]:
    """Recent dialogue and image tests; check-in and status checks are excluded."""
    with db() as conn:
        if getattr(conn, "postgres", False):
            cols = ("id,account_id,kind,trigger,status,created_at,message,duration_ms,details"
                    if status_only else "*")
            rows = conn.execute(f"""
                SELECT r.* FROM unnest(?::bigint[]) AS a(aid)
                CROSS JOIN LATERAL (
                    SELECT {cols} FROM runs WHERE account_id=a.aid AND kind IN ('chat','image')
                    ORDER BY id DESC LIMIT ?
                ) r ORDER BY r.account_id, r.id""", (list(dict.fromkeys(account_ids)), limit))
            result = {aid: [] for aid in account_ids}
            for row in rows:
                item = ({**dict(row), "details": _json_loads(row["details"], {})}
                        if status_only else row_to_run(row))
                result[row["account_id"]].append(item)
            return result
        return {aid: [row_to_run(row) for row in conn.execute(
            "SELECT * FROM runs WHERE account_id = ? AND kind IN ('chat','image') ORDER BY id DESC LIMIT ?",
            (aid, limit),
        )][::-1] for aid in account_ids}


def all_account_ids() -> list[int]:
    with db() as conn:
        rows = conn.execute(f"SELECT id FROM accounts WHERE pending_by IS NULL AND {_schedule_filter(conn)} ORDER BY id ASC").fetchall()
        return [int(row["id"]) for row in rows]


def claim_schedule_mark(account_id: int, kind: str, day: str, slot: str) -> bool:
    """原子占位：同一账户同一任务同一分钟只触发一次（服务重启也不会重复）。"""
    with db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO schedule_marks(account_id, kind, day, slot) VALUES(?, ?, ?, ?)",
            (account_id, kind, day, slot),
        )
        return cur.rowcount > 0


def cleanup_marks(keep_days: int = 7, now: datetime | None = None) -> None:
    ref = now.astimezone(TZ) if (now is not None and now.tzinfo is not None) else (now or now_cn())
    cutoff = (ref - timedelta(days=int(keep_days))).strftime("%Y-%m-%d")
    with db() as conn:
        conn.execute("DELETE FROM schedule_marks WHERE day < ?", (cutoff,))


def active_model_holds(aid, conn=None):
    if conn is None:
        with db() as current:
            return active_model_holds(aid, current)
    rows = conn.execute("""SELECT model, result, until_ts FROM model_variant_backoff
                           WHERE account_id=? AND until_ts>?""", (aid, time.time()))
    labels = {"RATE_LIMITED":"上游限流", "NO_ENTITLEMENT":"上游额度或权益不足",
              "QUEUED":"上游排队"}
    return {row["model"]: dict(until=row["until_ts"], reason=labels.get(row["result"], "模型冷却"))
            for row in rows}


def _cooldown_retry_after(exc) -> int:
    value = getattr(exc, "retry_after", 0)
    details = getattr(exc, "details", None)
    if not value and isinstance(details, dict):
        value = details.get("retry_after_sec") or 0
    try:
        seconds = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(1, min(seconds, 86400)) if seconds > 0 else 0


def note_chat_auth_error(aid, exc):
    details = getattr(exc, "details", None)
    if getattr(exc, "status_code", None) == 401 or auth_failure(getattr(exc,"result",""), str(exc), details):
        with db() as conn:
            _hold_auth(conn, aid)
        return True
    return False


def cool_on_error(aid, model, exc):
    """Persist only upstream rate/quota failures, never local policy or budget errors."""
    result = getattr(exc, "result", "")
    code = getattr(exc, "code", "")
    status = getattr(exc, "status_code", None)
    # A relay may use 403 for exhausted funds. Only an adapter's structured
    # classification may override that exclusion, never an arbitrary 403 body.
    details = getattr(exc, "details", None) or {}
    billing_denial = (code == "upstream_balance" and status == 403) or (
        result == "NO_ENTITLEMENT" and isinstance(details, dict)
        and details.get("code") == "upstream_balance" and details.get("status_code") == 403)
    if (not model or result in ("BUSY","QUEUED","COOLDOWN","UPSTREAM_REJECTED","AUTH_EXPIRED","FORBIDDEN")
            or code in ("policy_denied", "local_busy", "invalid_tools") or status == 401):
        return None
    text = str(exc).lower()
    if "http 401" in text or "11128" in text:
        return None
    if not billing_denial and (status == 403 or "http 403" in text):
        return None
    if billing_denial or status == 402 or result in ("NO_ENTITLEMENT","INSUFFICIENT_QUOTA","QUOTA_EXCEEDED") or any(
        token in text for token in ("insufficient_quota","insufficient balance","quota exceeded",
                                    "quota exhausted","余额不足","额度不足","无可用额度","额度已用完","积分不足","http 402")):
        kind, reason = "NO_ENTITLEMENT", "上游额度或权益不足"
    elif status == 429 or result == "RATE_LIMITED" or any(
        token in text for token in ("http 429","too many requests","rate_limit_exceeded","请求被限流")):
        kind, reason = "RATE_LIMITED", "上游限流"
    else:
        return None
    now = time.time()
    retry_after = _cooldown_retry_after(exc)
    until = now + (retry_after or 1800)
    with db() as conn:
        active = conn.execute(
            "SELECT until_ts FROM model_variant_backoff WHERE account_id=? AND model=? AND until_ts>?",
            (aid, model, now)).fetchone()
        if active and active[0] >= until:
            return active[0]
        row = conn.execute("""INSERT INTO model_variant_backoff(account_id,model,result,reason,until_ts,failures)
            SELECT id,?,?,?,?,1 FROM accounts WHERE id=?
            ON CONFLICT(account_id,model) DO UPDATE SET result=excluded.result, reason=excluded.reason,
            until_ts=max(model_variant_backoff.until_ts,excluded.until_ts), failures=model_variant_backoff.failures+1 RETURNING until_ts""",
            (model, kind, reason, until, aid)).fetchone()
        return row[0] if row else None


def model_backoff(account_id: int, model: str = "", *, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    if conn is None:
        with db() as current:
            return model_backoff(account_id, model, conn=current)
    now = time.time()
    row = conn.execute("SELECT result,reason,until_ts FROM model_backoff WHERE account_id=? AND until_ts>?",
                       (account_id, now)).fetchone()
    if row:
        return dict(row)
    if model:
        try:
            vrow = conn.execute(
                "SELECT result,reason,until_ts FROM model_variant_backoff WHERE account_id=? AND model=? AND until_ts>?",
                (account_id, model, now),
            ).fetchone()
            if vrow:
                return dict(vrow)
        except sqlite3.OperationalError:
            pass
    return None


def defer_model(account_id: int, result: str, reason: str, configured: float, retry_after: int, model: str = "") -> float | None:
    from .qoder_limits import delay

    with db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        now = time.time()
        if model and result not in ('AUTH_EXPIRED', 'FORBIDDEN'):
            row = conn.execute('SELECT * FROM model_variant_backoff WHERE account_id=? AND model=?',
                               (account_id, model)).fetchone()
            failures = 1
            if row and row['result'] == result and row['until_ts'] > now - 86400:
                failures += row['failures']
            seconds = delay(result, failures, configured, retry_after)
            if not seconds:
                return None
            until = max(now + seconds, row['until_ts'] if row else 0)
            conn.execute('''INSERT INTO model_variant_backoff(account_id,model,result,reason,until_ts,failures)
                            SELECT id,?,?,?,?,? FROM accounts WHERE id=?
                            ON CONFLICT(account_id,model) DO UPDATE SET result=excluded.result, reason=excluded.reason,
                            until_ts=excluded.until_ts, failures=excluded.failures''',
                         (model, result, reason[:180], until, failures, account_id))
            return until
        row = conn.execute('SELECT * FROM model_backoff WHERE account_id=?', (account_id,)).fetchone()
        failures = 1
        if row and row['result'] == result and row['until_ts'] > now - 86400:
            failures += row['failures']
        seconds = delay(result, failures, configured, retry_after)
        if not seconds:
            return None
        until = max(now + seconds, row['until_ts'] if row else 0)
        conn.execute('''INSERT INTO model_backoff(account_id,result,reason,until_ts,failures)
                        SELECT id,?,?,?,? FROM accounts WHERE id=?
                        ON CONFLICT(account_id) DO UPDATE SET result=excluded.result, reason=excluded.reason,
                        until_ts=excluded.until_ts, failures=excluded.failures''',
                     (result, reason[:180], until, failures, account_id))
        return until


def clear_model_backoff(account_id: int, model: str = "") -> None:
    now = time.time()
    with db() as conn:
        conn.execute('DELETE FROM model_backoff WHERE account_id=? AND until_ts<=?', (account_id, now))
        if model:
            conn.execute('DELETE FROM model_variant_backoff WHERE account_id=? AND model=? AND until_ts<=?',
                         (account_id, model, now))


def _reauth_failures_from_reason(reason: Any) -> int:
    match = re.match(r"^reauth_required:(\d+)(?::|$)", str(reason or ""))
    return int(match.group(1)) if match else 0


def is_reauth_cooldown(cooldown: dict[str, Any] | None) -> bool:
    return bool(cooldown and str(cooldown.get("reason") or "").startswith(REAUTH_COOLDOWN_PREFIX))


def reauth_backoff_active(account_id: int, *, now: float | None = None) -> bool:
    cooldown = get_cooldown(account_id)
    current = time.time() if now is None else float(now)
    return bool(is_reauth_cooldown(cooldown) and cooldown["until_ts"] > current)


def record_reauth_failure(account_id: int, reason_code: str = "") -> dict[str, Any]:
    """Enter or extend the exponential reauth backoff stored in cooldowns."""
    safe_code = str(reason_code or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,62}", safe_code):
        safe_code = ""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        row = conn.execute(
            "SELECT until_ts, reason FROM cooldowns WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        previous_active = bool(
            row and str(row["reason"] or "").startswith(REAUTH_COOLDOWN_PREFIX)
            and float(row["until_ts"]) > now
        )
        failures = (_reauth_failures_from_reason(row["reason"]) if row else 0) + 1
        seconds = min(
            REAUTH_BACKOFF_MAX_SEC,
            REAUTH_BACKOFF_BASE_SEC * (2 ** min(failures - 1, 10)),
        )
        until = now + seconds
        reason = f"{REAUTH_COOLDOWN_PREFIX}{failures}" + (f":{safe_code}" if safe_code else "")
        conn.execute(
            "INSERT INTO cooldowns(account_id, until_ts, reason, updated_at) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(account_id) DO UPDATE SET "
            "until_ts = excluded.until_ts, reason = excluded.reason, updated_at = excluded.updated_at",
            (account_id, float(until), reason[:200], now_str()),
        )
        return {
            "until_ts": until,
            "seconds": seconds,
            "failures": failures,
            "reason": reason,
            "entered": not previous_active,
        }


def clear_reauth_cooldown(account_id: int) -> None:
    with db() as conn:
        _clear_reauth_cooldown(conn, account_id)


def set_cooldown(account_id: int, until_ts: float, reason: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO cooldowns(account_id, until_ts, reason, updated_at) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(account_id) DO UPDATE SET "
            "until_ts = excluded.until_ts, reason = excluded.reason, updated_at = excluded.updated_at",
            (account_id, float(until_ts), str(reason)[:200], now_str()),
        )


def get_cooldown(account_id: int) -> dict[str, Any] | None:
    with db() as conn:
        row = conn.execute(
            "SELECT until_ts, reason, updated_at FROM cooldowns WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "until_ts": float(row["until_ts"]),
            "reason": row["reason"],
            "updated_at": row["updated_at"],
        }


def clear_cooldown(account_id: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM cooldowns WHERE account_id = ?", (account_id,))


def row_to_chat(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **history.unpack(row),
        "id": row["id"],
        "account_id": row["account_id"],
        "model": row["model"],
        "prompt": row["prompt"],
        "response": row["response"],
        "status": row["status"],
        "error": row["error"],
        "duration_ms": row["duration_ms"],
        "tokens": row["tokens"],
        "credits": row["credits"],
        "created_at": row["created_at"],
    }


def insert_chat(
    account_id: int,
    model: str,
    prompt: str,
    response: str,
    status: str,
    error: str,
    duration_ms: int,
    tokens: int,
    credits: float | None,
) -> dict[str, Any]:
    created_at = now_str()
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO chats(account_id, model, prompt, response, status, error, duration_ms, "
            "tokens, credits, created_at, archive_json) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                account_id,
                model,
                prompt,
                response,
                status,
                error,
                max(0, int(duration_ms)),
                max(0, int(tokens or 0)),
                credits,
                created_at, history.encode(history.account(conn,account_id)),
            ),
        )
        row = conn.execute("SELECT * FROM chats WHERE id = ?", (cur.lastrowid,)).fetchone()
        return row_to_chat(row)


def list_chats(account_id: int, limit: int = 20) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 100))
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM chats WHERE account_id = ? ORDER BY id DESC LIMIT ?",
            (account_id, limit),
        ).fetchall()
        return [row_to_chat(row) for row in rows]


def status_runs(days: int = 60, limit: int = 5000) -> list[dict[str, Any]]:
    days = max(1, min(int(days), 120))
    since = (now_cn() - timedelta(days=days - 1)).strftime("%Y-%m-%d 00:00:00")
    with db() as conn:
        rows = conn.execute(
            "SELECT r.* FROM runs r "
            "WHERE r.created_at >= ? ORDER BY r.id ASC LIMIT ?",
            (since, max(1, min(int(limit), 20000))),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = row_to_run(row)
            out.append(item)
        return out
