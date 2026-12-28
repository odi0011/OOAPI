"""Security review round 3 regressions: egress, SQLi, paths, deserialization, rotation."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import (
    auth,
    chat,
    community_api,
    db,
    dot_bridge,
    extra_chat,
    gateway_db,
    login,
    main,
    oauth,
    openai_provider,
    openai_subscription,
    openai_web_image,
    platform_db,
    pricing,
    providers,
    relay_http,
    sharing,
    zcode_relay,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
ROTATE_SCRIPT = DEPLOY / "rotate_secrets.py"
BACKUP_SCRIPT = DEPLOY / "backup_db.py"
RESTORE_SCRIPT = DEPLOY / "restore_drill.py"


def _addrinfo(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
    return [(family, socket.SOCK_STREAM, 6, "", sockaddr)]


def _clean_env(**overrides):
    env = os.environ.copy()
    for name in (
        "ODAI_BACKUP_MARKER",
        "ODAI_BACKUP_MARKER_PATH",
        "ODAI_BACKUP_ENCRYPTION_KEY_FILE",
        "ODAI_BACKUP_OFFSITE_DIR",
        "ODAI_BACKUP_OFFSITE_TARGET",
        "SIGNIN_PANEL_DATA_DIR",
        "ODAI_CREDENTIAL_KEY",
        "ODAI_OPENAI_CREDENTIAL_KEY",
        "ODAI_CREDENTIAL_KEY_PREVIOUS",
        "ODAI_OPENAI_CREDENTIAL_KEY_PREVIOUS",
        "ODAI_OPENAI_KEY_ENABLED",
    ):
        env.pop(name, None)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    return env


class SSRFReviewTests(unittest.TestCase):
    def setUp(self):
        relay_http._cache.clear()
        self.addCleanup(relay_http._cache.clear)

    def test_provider_and_login_non_relay_clients_attach_policy_hooks(self):
        class FakeClient:
            instances = []

            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs
                FakeClient.instances.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def request(self, method, url, **kwargs):
                return httpx.Response(200, json={})

        for module in (providers, login):
            FakeClient.instances.clear()
            with patch.object(module.httpx, "Client", FakeClient):
                if module is providers:
                    code, body, _ = module._http("GET", "https://example.com/x", {})
                    self.assertEqual(code, 200)
                else:
                    response = module._request("GET", "https://example.com/x")
                    self.assertEqual(response.status_code, 200)
            hook = FakeClient.instances[-1]["event_hooks"]["request"][0]
            with self.assertRaises(httpx.ConnectError):
                hook(httpx.Request("GET", "http://169.254.169.254/latest/meta-data"))

    def test_codebuddy_mount_keeps_dedicated_transport_without_generic_hook(self):
        class FakeClient:
            instances = []

            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs
                FakeClient.instances.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def request(self, method, url, **kwargs):
                return httpx.Response(200, json={})

        proxy = "http://127.0.0.1:3128"
        mounts = {"https://www.codebuddy.ai": object()}
        with patch.object(providers, "httpx", httpx), \
                patch.object(providers.httpx, "Client", FakeClient), \
                patch.object(login, "httpx", httpx), \
                patch.object(login.httpx, "Client", FakeClient), \
                patch.object(providers.codebuddy_proxy, "mounts", return_value=mounts), \
                patch.object(login.codebuddy_proxy, "mounts", return_value=mounts):
            token = providers._PROXY.set(proxy)
            try:
                providers._http("GET", "https://www.codebuddy.ai/x", {})
            finally:
                providers._PROXY.reset(token)
            self.assertIs(FakeClient.instances[-1]["mounts"], mounts)
            self.assertNotIn("event_hooks", FakeClient.instances[-1])

            escapes = []

            class FakeLoginClient(FakeClient):
                def request(self, method, url, **kwargs):
                    escapes.append(url)
                    return httpx.Response(200, json={})

            FakeClient.instances.clear()
            with patch.object(login.httpx, "Client", FakeLoginClient):
                token = login._LOGIN_PROXY.set(proxy)
                try:
                    login._request("GET", "https://www.codebuddy.ai/x")
                finally:
                    login._LOGIN_PROXY.reset(token)
            self.assertIs(FakeClient.instances[-1]["mounts"], mounts)
            self.assertNotIn("event_hooks", FakeClient.instances[-1])

    def test_pricing_oauth_openai_and_zcode_clients_wire_ssrf_hooks(self):
        captured = []

        class FakeClient:
            def __init__(self, *args, **kwargs):
                captured.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, **kwargs):
                if url.endswith("/dns-query"):
                    return httpx.Response(200, json={"Status": 0, "Answer": []})
                return httpx.Response(200, json={})

            def post(self, url, **kwargs):
                return httpx.Response(500, json={})

        # pricing
        captured.clear()
        with patch.object(pricing.httpx, "Client", FakeClient):
            with self.assertRaises(Exception):
                pricing._fetch_litellm(None)
        self.assertIn("request", captured[0]["event_hooks"])
        self.assertFalse(captured[0]["trust_env"])
        with self.assertRaises(httpx.ConnectError):
            captured[0]["event_hooks"]["request"][0](httpx.Request("GET", "http://127.0.0.1/"))

        # oauth
        captured.clear()
        with patch.object(oauth.httpx, "Client", FakeClient):
            with self.assertRaises(Exception):
                oauth._exchange_gitee(
                    {"client_id": "c", "client_secret": "s"}, "code", "https://example.test/cb", "v"
                )
        self.assertIn("request", captured[0]["event_hooks"])
        self.assertFalse(captured[0]["trust_env"])
        self.assertFalse(captured[0]["follow_redirects"])
        with self.assertRaises(httpx.ConnectError):
            captured[0]["event_hooks"]["request"][0](httpx.Request("GET", "http://169.254.169.254/"))

        # openai provider sync/async fixed-origin allowlist
        captured.clear()
        with patch.object(openai_provider.httpx, "Client", FakeClient):
            client = openai_provider._sync_client(5, "http://127.0.0.1:3128")
            self.assertIsInstance(client, FakeClient)
        kwargs = captured[-1]
        hook = kwargs["event_hooks"]["request"][0]
        with self.assertRaises(httpx.ConnectError):
            hook(httpx.Request("GET", "https://evil.example/v1"))
        with patch.object(relay_http, "public_address", side_effect=AssertionError("proxy DoH")):
            request = httpx.Request("GET", "https://api.openai.com/v1/models")
            hook(request)
            self.assertEqual(request.url.host, "api.openai.com")

        captured.clear()
        with patch.object(openai_provider.httpx, "AsyncClient", FakeClient):
            async_client = openai_provider._async_client(5, None)
            self.assertIsInstance(async_client, FakeClient)
        async_hook = captured[-1]["event_hooks"]["request"][0]
        with self.assertRaises(httpx.ConnectError):
            asyncio.run(async_hook(httpx.Request("GET", "https://evil.example/v1")))

        # openai subscription token request fixed origin
        captured.clear()
        with patch.object(openai_subscription.httpx, "Client", FakeClient):
            with self.assertRaises(openai_subscription.SubscriptionError):
                openai_subscription._token_request({}, None)
        hook = captured[0]["event_hooks"]["request"][0]
        with self.assertRaises(httpx.ConnectError):
            hook(httpx.Request("GET", "https://evil.example/oauth/token"))
        self.assertFalse(captured[0]["trust_env"])
        self.assertFalse(captured[0]["follow_redirects"])

        # web image client (download_url host is untrusted)
        captured.clear()
        with patch.object(openai_web_image.httpx, "Client", FakeClient):
            openai_web_image._web_client("http://127.0.0.1:3128", 10)
        hook = captured[0]["event_hooks"]["request"][0]
        with self.assertRaises(httpx.ConnectError):
            hook(httpx.Request("GET", "http://169.254.169.254/secret"))
        with self.assertRaises(httpx.ConnectError):
            hook(httpx.Request("GET", "https://127.0.0.1/secret"))

        # zcode relay
        captured.clear()
        with patch.object(zcode_relay.httpx, "Client", FakeClient):
            zcode_relay._client_version("token", None)
        self.assertIn("request", captured[0]["event_hooks"])

    def test_dot_webhook_rejects_multicast_and_ipv4_mapped_private(self):
        for address in ("224.0.1.1", "ff02::1", "::ffff:127.0.0.1", "169.254.169.254"):
            with self.subTest(address=address), \
                    patch.object(dot_bridge.socket, "getaddrinfo", return_value=_addrinfo(address)):
                with self.assertRaises(dot_bridge._CallbackError) as caught:
                    dot_bridge._webhook_post(
                        "https://callback.example.test/events", b"{}", {}
                    )
                self.assertEqual(caught.exception.reason, "non_public_address")

    def test_public_address_rejects_multicast_and_mapped_private(self):
        for address in ("224.0.1.1", "ff02::1", "::ffff:10.0.0.1", "100.64.0.1"):
            with self.subTest(address=address):
                with self.assertRaises(ValueError):
                    relay_http.public_address(address)


class SQLInjectionReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=self.tmp, DB_PATH=self.tmp / "panel.db"))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        self.admin = auth.register_user("sqli-admin", "password123")
        self.aid = db.create_account("zcode", "sqli-account", {"token": "t"}, {"uid": "u1"})
        self.gid = gateway_db.create_group({
            "name": "sqli-group", "members": [{"account_id": self.aid}],
        })["id"]

    def test_dynamic_filters_and_sort_are_parameterized_or_whitelisted(self):
        payload = "' OR 1=1 --"
        platform_db.log_audit(
            user_id=self.admin["id"], username="sqli-admin", category="mutate",
            action="test", target_type="user", target_id="1", summary="harmless",
        )
        self.assertEqual(platform_db.list_audit_logs(q=payload), [])
        self.assertEqual(platform_db.list_audit_logs(q="harmless")[0]["summary"], "harmless")
        self.assertEqual(gateway_db.list_model_prices(search=payload)["total"], 0)
        self.assertEqual(gateway_db.list_usage_logs(filters={"group": payload}), [])
        with db.db() as conn:
            with self.assertRaises(ValueError):
                gateway_db._percentile_point(conn, "latency_ms; DROP TABLE users", "a", "z", 1, 50)
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
            )

        result = sharing.overview(
            manage=True, user=self.admin, sort="id; DROP TABLE users --", q=payload,
            log_q=payload,
        )
        self.assertIn("accounts", result)
        with db.db() as conn:
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
            )

        with self.assertRaises(HTTPException) as caught:
            sharing.batch({"ids": [self.aid], "kind": "test; DROP TABLE users --", "mode": "inherit"}, self.admin)
        self.assertEqual(caught.exception.status_code, 422)
        with db.db() as conn:
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
            )


class PathReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.multiple(db, DATA_DIR=self.root, DB_PATH=self.root / "panel.db")
        )
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})

    def test_backup_rejects_symlinked_database_source(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = root / "data"
        data.mkdir()
        secret = root / "outside.db"
        secret.write_bytes(b"outside-secret-content")
        (data / "panel.db").symlink_to(secret)
        dest = root / "backups"
        result = subprocess.run(
            [sys.executable, str(BACKUP_SCRIPT), "--data-dir", str(data), "--dest", str(dest)],
            capture_output=True, text=True, env=_clean_env(),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a regular file", result.stderr)
        self.assertNotIn("outside-secret-content", result.stdout + result.stderr)
        self.assertFalse(dest.exists())

    def test_restore_work_dir_overlapping_data_parent_is_refused(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        backup = root / "backups" / "20260101-010101"
        backup.mkdir(parents=True)
        (backup / "panel.db").write_bytes(b"not needed before work-dir check")
        manifest = {"timestamp": "20260101-010101", "files": [
            {"name": "panel.db", "size": len(b"not needed before work-dir check"),
             "sha256": "0" * 64}
        ]}
        (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        container = root / "container"
        data = container / "data"
        data.mkdir(parents=True)
        result = subprocess.run(
            [sys.executable, str(RESTORE_SCRIPT), "--backup-dir", str(backup),
             "--work-dir", str(container), "--data-dir", str(data)],
            capture_output=True, text=True, env=_clean_env(),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing work directory overlapping data directory", result.stderr)

    def test_preview_rejects_symlink_escape_and_serves_regular_png(self):
        aid = db.create_account("zcode", "preview", {"token": "t"}, {})
        run = db.insert_run(aid, "image", "manual", "success", "OK", "ok", {}, 1)
        path = db.test_image_path(aid, run["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        outside = self.root.parent / ("outside-%s.png" % secrets.token_hex(4))
        outside.write_bytes(b"SecretOutside")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        path.symlink_to(outside)
        with self.assertRaises(HTTPException) as caught:
            main.test_image_preview(aid, run["id"], None)
        self.assertEqual(caught.exception.status_code, 404)
        path.unlink()
        path.write_bytes(b"\x89PNG\r\n\x1a\nregular")
        response = main.test_image_preview(aid, run["id"], None)
        self.assertEqual(response.body, b"\x89PNG\r\n\x1a\nregular")

    def test_static_and_avatar_paths_do_not_escape(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        for path in ("/static/../app/main.py", "/static/%2e%2e/%2e%2e/app/main.py"):
            response = client.get(path)
            self.assertNotEqual(response.status_code, 200)
            self.assertNotIn("FastAPI", response.text)

        now = db.now_str()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO users(id,username,password_hash,role,permissions,avatar,email,enabled,created_at,updated_at) "
                "VALUES(1,'u','x','viewer','[]','https://evil.example/x.png','',1,?,?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO users(id,username,password_hash,role,permissions,avatar,email,enabled,created_at,updated_at) "
                "VALUES(2,'v','x','viewer','[]','/static/avatars/lorelei-01.svg','',1,?,?)",
                (now, now),
            )
        profiles = community_api.public_profiles([1, 2])
        self.assertEqual(profiles[1][1], "")
        self.assertEqual(profiles[2][1], "/static/avatars/lorelei-01.svg")


class DeserializationReviewTests(unittest.TestCase):
    def test_server_code_uses_no_dangerous_deserialization_or_templating(self):
        import re
        banned = re.compile(
            r"(?<![\w.])(?:pickle|yaml|marshal|shelve|dill|tarfile|zipfile)\b"
            r"|(?<![\w.])(?:eval|exec)\s*\("
            r"|shell\s*=\s*True"
        )
        offenders = []
        for folder in (ROOT / "app", ROOT / "deploy"):
            for path in folder.rglob("*.py"):
                text = path.read_text(encoding="utf-8")
                match = banned.search(text)
                if match:
                    offenders.append((str(path.relative_to(ROOT)), match.group(0)))
        self.assertEqual(offenders, [])

    def test_invalid_json_credentials_raise_without_side_effects(self):
        for app in ("workbuddy", "qoder", "newapi", "sub2api"):
            with self.subTest(app=app):
                with self.assertRaises(ValueError):
                    providers.parse_credential(app, "{bad json")
        with self.assertRaises(openai_subscription.SubscriptionError):
            openai_subscription.validate_login_fields({"login_email": "bad email"})


def _create_panel_db(path: Path, marker: str = "panel-secret") -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT);
            CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER);
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            """
        )
        conn.execute("INSERT INTO users (username) VALUES (?)", (marker,))
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", ("marker", marker))
        conn.commit()
    finally:
        conn.close()


def _create_community_db(path: Path, marker: str = "community-secret") -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("room2", marker))
        conn.commit()
    finally:
        conn.close()


class CredentialRotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old_key = Fernet.generate_key().decode("ascii")
        self.new_key = Fernet.generate_key().decode("ascii")
        self.enterContext(patch.multiple(
            db, DATA_DIR=self.tmp, DB_PATH=self.tmp / "panel.db"
        ))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        self.env = {
            "ODAI_CREDENTIAL_KEY": self.old_key,
            "ODAI_OPENAI_CREDENTIAL_KEY": "",
            "ODAI_CREDENTIAL_KEY_PREVIOUS": "",
            "ODAI_OPENAI_CREDENTIAL_KEY_PREVIOUS": "",
            "ODAI_OPENAI_KEY_ENABLED": "1",
        }
        self.enterContext(patch.dict(os.environ, self.env, clear=False))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({
            "auth": {"registration_enabled": True, "require_email_verification": False},
            "smtp": {"enabled": True, "password": "smtp-rotation-secret"},
        })
        self.user = auth.register_user("rotate-user", "password123")
        self.aid = db.create_account(
            "zcode", "rotate-account", {"token": "account-rotation-secret"},
            {"uid": "u1", "email": "rotate@example.com", "proxy_mode": "custom",
             "proxy_url": "http://proxy-user:proxy-pass@127.0.0.1:8080"},
        )
        self.official_id = db.create_account(
            "openai", "rotate-official-key",
            {"api_key": "sk-proj-rotation-fixture-0001"}, {},
        )
        self.oauth_id = db.create_account(
            "openai", "rotate-official-oauth",
            {"auth_mode": "chatgpt_oauth", "access_token": "at_rotation_fixture",
             "account_id": "acct_rotation_fixture", "expires_at": 4102444800},
            {},
        )
        self.code_item, = platform_db.create_redeem_codes(
            {"name": "rotation", "amount_od": 1, "max_uses": 1},
            created_by=self.user["id"],
        )
        self.code = self.code_item["code"]
        platform_db.redeem_code_for_user(self.code, user_id=self.user["id"], username="rotate-user")
        self.log_code_item, = platform_db.create_redeem_codes(
            {"name": "rotation-log", "amount_od": 1, "max_uses": 1, "code": "OD-ROTATION-LOG-0001"},
            created_by=self.user["id"],
        )
        platform_db.redeem_code_for_user("OD-ROTATION-LOG-0001", user_id=self.user["id"])
        self.unused_item, = platform_db.create_redeem_codes(
            {"name": "rotation-unused", "amount_od": 1, "max_uses": 1, "code": "OD-ROTATION-UNUSED-1"},
            created_by=self.user["id"],
        )
        # Encrypted Dot rows use raw Fernet tokens under the same vault key.
        old_vault = Fernet(self.old_key.encode("ascii"))
        with db.db() as conn:
            dot_bridge.ensure_schema(conn)
            connector = old_vault.encrypt(b"odai_dot_rotation_fixture").decode("ascii")
            conn.execute(
                "INSERT INTO dot_connectors(account_id, token_hash, token_enc, created_at, rotated_at) "
                "VALUES(?,?,?,?,?)",
                (self.aid, "hash", connector, 1.0, 1.0),
            )
            payload = old_vault.encrypt(b'{"messages":[]}').decode("ascii")
            result = old_vault.encrypt(b'{"content":"ok"}').decode("ascii")
            conn.execute(
                """INSERT INTO dot_tasks(
                       id, account_id, queue, creator, idempotency_key, fingerprint,
                       instructions, payload_enc, status, available_at, expires, created, updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("task_rot", self.aid, "dot", "odai", "idem", "fp", "i", payload,
                 "completed", 1.0, 9999999999.0, 1.0, 1.0),
            )
            conn.execute("UPDATE dot_tasks SET result_enc=? WHERE id=?", (result, "task_rot"))
            secret = old_vault.encrypt(b"whsec_rotation").decode("ascii")
            conn.execute(
                """INSERT INTO dot_subscriptions(
                       id, account_id, queue, name, url, secret_enc, old_secret_enc,
                       rotate_until, expires, active, verified_until, created, updated)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("sub_rot", self.aid, "dot", "task.available", "https://callback.example/events",
                 secret, old_vault.encrypt(b"whsec_old").decode("ascii"), 1.0, 9999999999.0,
                 1, 1.0, 1.0, 1.0),
            )

    def _raw(self, sql, params=()):
        with db.db() as conn:
            return conn.execute(sql, params).fetchone()

    def test_previous_key_reads_old_data_and_migration_reencrypts_everything(self):
        self.assertEqual(db.load_settings()["smtp"]["password"], "smtp-rotation-secret")
        self.assertEqual(
            db.get_account_secret(self.aid)["credential"]["token"],
            "account-rotation-secret",
        )
        self.assertEqual(
            db.get_account_secret(self.official_id)["credential"]["api_key"],
            "sk-proj-rotation-fixture-0001",
        )
        self.assertEqual(
            db.get_account_secret(self.oauth_id)["credential"]["access_token"],
            "at_rotation_fixture",
        )

        # Rotate: new current key + old previous key; old data remains readable immediately.
        with patch.dict(os.environ, {
            **self.env,
            "ODAI_CREDENTIAL_KEY": self.new_key,
            "ODAI_CREDENTIAL_KEY_PREVIOUS": self.old_key,
        }, clear=False):
            self.assertEqual(
                db.get_account_secret(self.aid)["credential"]["token"],
                "account-rotation-secret",
            )
            listed_codes = {item["id"]: item["code"] for item in platform_db.list_redeem_codes()}
            self.assertEqual(listed_codes[self.code_item["id"]], self.code_item["code"])
            with db.db() as conn:
                stats = db.rotate_credential_secrets(conn)
            self.assertEqual(stats["failed"], 0)
            for key in ("accounts_credential", "accounts_profile", "settings",
                        "redeem_codes", "redeem_logs", "dot_connectors",
                        "dot_tasks", "dot_subscriptions"):
                self.assertGreaterEqual(stats[key], 1, key)

        # With only the new key configured, every migrated value is still readable.
        with patch.dict(os.environ, {
            **self.env,
            "ODAI_CREDENTIAL_KEY": self.new_key,
            "ODAI_CREDENTIAL_KEY_PREVIOUS": "",
        }, clear=False):
            self.assertEqual(db.load_settings()["smtp"]["password"], "smtp-rotation-secret")
            self.assertEqual(
                db.get_account_secret(self.aid)["credential"]["token"],
                "account-rotation-secret",
            )
            self.assertEqual(
                db.get_account_secret(self.aid)["profile"]["proxy_url"],
                "http://proxy-user:proxy-pass@127.0.0.1:8080",
            )
            self.assertEqual(
                db.get_account_secret(self.official_id)["credential"]["api_key"],
                "sk-proj-rotation-fixture-0001",
            )
            self.assertEqual(
                db.get_account_secret(self.oauth_id)["credential"]["access_token"],
                "at_rotation_fixture",
            )
            listed_codes = {item["id"]: item["code"] for item in platform_db.list_redeem_codes()}
            self.assertEqual(listed_codes[self.code_item["id"]], self.code_item["code"])
            self.assertIn(self.code_item["code"], {item["code"] for item in platform_db.list_redeem_logs()})
            # The unused code must still be found and redeemed after old key removal.
            result = platform_db.redeem_code_for_user(
                "OD-ROTATION-UNUSED-1", user_id=self.user["id"]
            )
            self.assertEqual(result["code"], "OD-ROTATION-UNUSED-1")

            new_vault = Fernet(self.new_key.encode("ascii"))
            raw_cred = self._raw("SELECT credential FROM accounts WHERE id=?", (self.aid,))["credential"]
            self.assertTrue(raw_cred.startswith(db.CREDENTIAL_ENC_PREFIX))
            self.assertEqual(json.loads(new_vault.decrypt(raw_cred[len(db.CREDENTIAL_ENC_PREFIX):].encode()))["token"],
                             "account-rotation-secret")
            raw_settings = self._raw("SELECT value FROM settings WHERE key='schedule'")["value"]
            self.assertEqual(json.loads(new_vault.decrypt(raw_settings[len(db.CREDENTIAL_ENC_PREFIX):].encode()))["smtp"]["password"],
                             "smtp-rotation-secret")
            raw_code = self._raw("SELECT code FROM redeem_codes WHERE id=?", (self.code_item["id"],))["code"]
            self.assertEqual(new_vault.decrypt(raw_code[len(db.CREDENTIAL_ENC_PREFIX):].encode()).decode(),
                             self.code_item["code"])
            raw_dot = self._raw("SELECT token_enc FROM dot_connectors WHERE account_id=?", (self.aid,))["token_enc"]
            self.assertEqual(new_vault.decrypt(raw_dot.encode()).decode(), "odai_dot_rotation_fixture")
            raw_task = self._raw("SELECT payload_enc, result_enc FROM dot_tasks WHERE id='task_rot'")
            self.assertEqual(json.loads(new_vault.decrypt(raw_task["payload_enc"].encode())), {"messages": []})
            self.assertEqual(json.loads(new_vault.decrypt(raw_task["result_enc"].encode())), {"content": "ok"})
            raw_sub = self._raw("SELECT secret_enc, old_secret_enc FROM dot_subscriptions WHERE id='sub_rot'")
            self.assertEqual(new_vault.decrypt(raw_sub["secret_enc"].encode()).decode(), "whsec_rotation")
            self.assertEqual(new_vault.decrypt(raw_sub["old_secret_enc"].encode()).decode(), "whsec_old")

            with db.db() as conn:
                again = db.rotate_credential_secrets(conn)
            self.assertEqual(sum(again.values()), 0)

    def test_missing_previous_key_reports_failures_without_corrupting_data(self):
        before = self._raw("SELECT credential FROM accounts WHERE id=?", (self.aid,))["credential"]
        with patch.dict(os.environ, {
            **self.env,
            "ODAI_CREDENTIAL_KEY": self.new_key,
            "ODAI_CREDENTIAL_KEY_PREVIOUS": "",
        }, clear=False):
            with db.db() as conn:
                stats = db.rotate_credential_secrets(conn)
        self.assertGreater(stats["failed"], 0)
        self.assertEqual(self._raw("SELECT credential FROM accounts WHERE id=?", (self.aid,))["credential"], before)


class RotationScriptsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.old_key = Fernet.generate_key().decode("ascii")
        self.new_key = Fernet.generate_key().decode("ascii")

    def _run(self, args, env=None):
        return subprocess.run(
            [sys.executable, str(args[0]), *[str(a) for a in args[1:]]],
            capture_output=True, text=True, env=env or _clean_env(),
        )

    def test_credential_and_session_subcommands_using_temp_database(self):
        env_old = _clean_env(
            SIGNIN_PANEL_DATA_DIR=self.data,
            ODAI_CREDENTIAL_KEY=self.old_key,
            ODAI_OPENAI_KEY_ENABLED="1",
        )
        setup_code = (
            "import sys; sys.path.insert(0, %r);"
            "from pathlib import Path;"
            "from app import db, auth, platform_db;"
            "root=Path(%r);"
            "db.DATA_DIR=root; db.DB_PATH=root/'panel.db';"
            "db.init_db(); platform_db.ensure_tables();"
            "db.save_settings({'auth':{'registration_enabled':True,'require_email_verification':False},'smtp':{'password':'script-secret'}});"
            "u=auth.register_user('script-user','password123');"
            "a=db.create_account('zcode','script-account',{'token':'script-account-secret'},{});"
            "tok=auth.create_session(u['id']);"
            "open(str(root/'token.txt'),'w').write(tok);"
            "print(a)"
        ) % (str(ROOT), str(self.data))
        setup = subprocess.run(
            [sys.executable, "-c", setup_code], capture_output=True, text=True, env=env_old
        )
        self.assertEqual(setup.returncode, 0, setup.stderr)
        token = (self.data / "token.txt").read_text(encoding="utf-8")

        dry = self._run(
            [ROTATE_SCRIPT, "credential", "--data-dir", self.data],
            env=_clean_env(ODAI_CREDENTIAL_KEY=self.new_key,
                           ODAI_CREDENTIAL_KEY_PREVIOUS=self.old_key,
                           ODAI_OPENAI_KEY_ENABLED="1"),
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("dry-run", dry.stdout)
        self.assertNotIn(self.old_key, dry.stdout + dry.stderr)
        self.assertNotIn(self.new_key, dry.stdout + dry.stderr)

        applied = self._run(
            [ROTATE_SCRIPT, "credential", "--data-dir", self.data, "--apply"],
            env=_clean_env(ODAI_CREDENTIAL_KEY=self.new_key,
                           ODAI_CREDENTIAL_KEY_PREVIOUS=self.old_key,
                           ODAI_OPENAI_KEY_ENABLED="1"),
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("applied:", applied.stdout)
        self.assertIn("failed=0", applied.stdout)
        self.assertNotIn(self.old_key, applied.stdout + applied.stderr)
        self.assertNotIn(self.new_key, applied.stdout + applied.stderr)

        # Verify via the app with only the new key configured.
        verify_env = _clean_env(
            SIGNIN_PANEL_DATA_DIR=self.data,
            ODAI_CREDENTIAL_KEY=self.new_key,
            ODAI_OPENAI_KEY_ENABLED="1",
        )
        verify_code = (
            "import sys; sys.path.insert(0, %r);"
            "from pathlib import Path;"
            "from app import db;"
            "root=Path(%r); db.DATA_DIR=root; db.DB_PATH=root/'panel.db';"
            "assert db.load_settings()['smtp']['password']=='script-secret';"
            "assert db.get_account_secret(1)['credential']['token']=='script-account-secret';"
            "print('ok')"
        ) % (str(ROOT), str(self.data))
        verify = subprocess.run(
            [sys.executable, "-c", verify_code], capture_output=True, text=True, env=verify_env
        )
        self.assertEqual(verify.returncode, 0, verify.stderr)

        sessions = self._run(
            [ROTATE_SCRIPT, "sessions", "--data-dir", self.data, "--apply"],
            env=env_old,
        )
        self.assertEqual(sessions.returncode, 0, sessions.stderr)
        self.assertIn("revoked=1", sessions.stdout)
        self.assertNotIn(token, sessions.stdout + sessions.stderr)
        check_code = (
            "import sys; sys.path.insert(0, %r);"
            "from pathlib import Path;"
            "from app import db, auth;"
            "root=Path(%r); db.DATA_DIR=root; db.DB_PATH=root/'panel.db';"
            "assert auth.get_user_by_token(open(str(root/'token.txt')).read()) is None;"
            "print('ok')"
        ) % (str(ROOT), str(self.data))
        check = subprocess.run(
            [sys.executable, "-c", check_code], capture_output=True, text=True, env=env_old
        )
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_gateway_vault_rotation_reencrypts_sealed_keys_and_traces(self):
        from app import gateway_db, trace_store

        old_key = Fernet.generate_key()
        vault_path = self.data / ".gateway-vault"
        vault_path.write_bytes(old_key)
        os.chmod(vault_path, 0o600)
        old_vault = Fernet(old_key)
        conn = sqlite3.connect(str(self.data / "panel.db"))
        try:
            conn.execute("CREATE TABLE gateway_keys (id INTEGER PRIMARY KEY, sealed_key BLOB)")
            conn.execute(
                "CREATE TABLE test_traces (log_id INTEGER PRIMARY KEY, expires INTEGER, payload BLOB)"
            )
            conn.execute(
                "INSERT INTO gateway_keys(id, sealed_key) VALUES(1, ?)",
                (old_vault.encrypt(b"sk-od-gateway-key-fixture"),),
            )
            trace_payload = b'{"hello":"trace"}'
            import zlib
            conn.execute(
                "INSERT INTO test_traces(log_id, expires, payload) VALUES(1, 9999999999, ?)",
                (old_vault.encrypt(zlib.compress(trace_payload)),),
            )
            conn.commit()
        finally:
            conn.close()
        # Create an old compaction token with the old vault key derivation.
        import hashlib
        old_compaction = Fernet(
            base64.urlsafe_b64encode(hashlib.sha256(old_key + b"odai-compaction-v1").digest())
        )
        token = "odai1_" + old_compaction.encrypt(
            json.dumps({"v": 1, "text": "old-compaction"}).encode("utf-8")
        ).decode("ascii")

        dry = self._run(
            [ROTATE_SCRIPT, "gateway-vault", "--data-dir", self.data],
            env=_clean_env(),
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("dry-run: sealed=1 traces=1", dry.stdout)
        self.assertEqual(vault_path.read_bytes(), old_key)

        applied = self._run(
            [ROTATE_SCRIPT, "gateway-vault", "--data-dir", self.data, "--apply"],
            env=_clean_env(),
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("applied: sealed=1 traces=1", applied.stdout)
        self.assertNotIn(old_key.decode("ascii"), applied.stdout + applied.stderr)
        new_key = vault_path.read_bytes()
        self.assertNotEqual(new_key, old_key)
        self.assertEqual((self.data / ".gateway-vault.previous").read_bytes(), old_key)
        self.assertEqual(vault_path.stat().st_mode & 0o777, 0o600)
        new_vault = Fernet(new_key)
        conn = sqlite3.connect(str(self.data / "panel.db"))
        try:
            sealed = conn.execute("SELECT sealed_key FROM gateway_keys WHERE id=1").fetchone()[0]
            payload = conn.execute("SELECT payload FROM test_traces WHERE log_id=1").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(new_vault.decrypt(sealed), b"sk-od-gateway-key-fixture")
        import zlib
        self.assertEqual(
            json.loads(zlib.decompress(new_vault.decrypt(payload))),
            {"hello": "trace"},
        )
        # Both old compaction tokens and new ones work while previous key is retained.
        with patch.multiple(db, DATA_DIR=self.data, DB_PATH=self.data / "panel.db"):
            self.assertEqual(trace_store.read_admin(1), {"hello": "trace"})
            self.assertEqual(gateway_db.unseal_compaction(token), "old-compaction")
            new_token = gateway_db.seal_compaction("new-compaction")
            self.assertEqual(gateway_db.unseal_compaction(new_token), "new-compaction")

    def _write_key(self, name, key):
        path = self.tmp / name
        path.write_bytes(key.encode("ascii"))
        os.chmod(path, 0o600)
        return path

    def test_backup_reencryption_rotates_key_without_leaking_or_losing_data(self):
        _create_panel_db(self.data / "panel.db", "panel-rotation-secret")
        _create_community_db(self.data / "community.sqlite", "community-rotation-secret")
        old_file = self._write_key("old.key", self.old_key)
        new_file = self._write_key("new.key", self.new_key)
        dest = self.tmp / "backups"
        backup_env = _clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=old_file)
        backup = self._run(
            [BACKUP_SCRIPT, "--data-dir", self.data, "--dest", dest], env=backup_env
        )
        self.assertEqual(backup.returncode, 0, backup.stderr)
        source = next(path for path in dest.iterdir() if path.is_dir())
        before_manifest = (source / "manifest.json").read_bytes()

        # Wrong old key fails without creating destination or leaking keys.
        wrong = self._write_key("wrong.key", Fernet.generate_key().decode("ascii"))
        bad_dest = self.tmp / "bad-dest"
        bad = self._run([
            ROTATE_SCRIPT, "backup", "--source", source, "--dest", bad_dest,
            "--old-key-file", wrong, "--new-key-file", new_file, "--apply",
        ])
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("decrypt", bad.stderr.lower())
        self.assertFalse(bad_dest.exists())
        for key in (self.old_key, self.new_key, wrong.read_text()):
            self.assertNotIn(key, bad.stdout + bad.stderr)

        rotated = self.tmp / "rotated"
        result = self._run([
            ROTATE_SCRIPT, "backup", "--source", source, "--dest", rotated,
            "--old-key-file", old_file, "--new-key-file", new_file, "--apply",
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("backup re-encryption ok", result.stdout)
        for key in (self.old_key, self.new_key):
            self.assertNotIn(key, result.stdout + result.stderr)
        # Source backup is untouched and remains readable with old key.
        self.assertEqual((source / "manifest.json").read_bytes(), before_manifest)
        old_restore = self._run(
            [RESTORE_SCRIPT, "--backup-dir", source, "--work-dir", self.tmp / "old-work",
             "--data-dir", self.data],
            env=_clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=old_file),
        )
        self.assertEqual(old_restore.returncode, 0, old_restore.stderr)
        self.assertIn("summary: status=ok", old_restore.stdout)
        # Rotated destination decrypts with new key and contains original data.
        new_restore = self._run(
            [RESTORE_SCRIPT, "--backup-dir", rotated, "--work-dir", self.tmp / "new-work",
             "--data-dir", self.data],
            env=_clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=new_file),
        )
        self.assertEqual(new_restore.returncode, 0, new_restore.stderr)
        self.assertIn("summary: status=ok", new_restore.stdout)
        conn = sqlite3.connect(str(self.tmp / "new-work" / "panel.db"))
        try:
            self.assertEqual(
                conn.execute("SELECT value FROM settings WHERE key='marker'").fetchone()[0],
                "panel-rotation-secret",
            )
        finally:
            conn.close()
        # Old key must not decrypt the rotated backup.
        wrong_new = self._run(
            [RESTORE_SCRIPT, "--backup-dir", rotated, "--work-dir", self.tmp / "wrong-work",
             "--data-dir", self.data],
            env=_clean_env(ODAI_BACKUP_ENCRYPTION_KEY_FILE=old_file),
        )
        self.assertNotEqual(wrong_new.returncode, 0)
        self.assertIn("decrypt", (wrong_new.stdout + wrong_new.stderr).lower())


if __name__ == "__main__":
    unittest.main()
