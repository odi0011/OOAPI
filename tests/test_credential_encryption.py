"""At-rest encryption tests for credentials, settings, redeem codes and profile proxies."""

import json
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, db, gateway_db, history, main, platform_db, sharing
from app.hosting.precheck import _check_credential


class EncryptionTestBase(unittest.TestCase):
    key_enabled = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.enterContext(patch.multiple(
            db, DATA_DIR=self.directory, DB_PATH=self.directory / "panel.db"
        ))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        self.vault_key = Fernet.generate_key().decode("ascii")
        env = {
            "ODAI_CREDENTIAL_KEY": self.vault_key if self.key_enabled else "",
            "ODAI_OPENAI_CREDENTIAL_KEY": "",
            "ODAI_OPENAI_KEY_ENABLED": "",
        }
        self.enterContext(patch.dict(os.environ, env, clear=False))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {
            "registration_enabled": True,
            "require_email_verification": False,
        }})
        self.password = "password123"
        self.admin = auth.register_user("enc-admin", self.password)
        self.uid = auth.register_user("enc-user", self.password)["id"]

    def raw_row(self, sql, params=()):
        with db.db() as conn:
            return conn.execute(sql, params).fetchone()


class CredentialEncryptionTests(EncryptionTestBase):
    def test_vault_helpers_and_key_priority(self):
        secret = "vault-secret-value"
        token = db.encrypt_text(secret)
        self.assertTrue(token.startswith("enc:v1:"))
        self.assertTrue(db.is_encrypted(token))
        self.assertFalse(db.is_encrypted(secret))
        self.assertEqual(db.decrypt_text(token), secret)
        self.assertEqual(db.decrypt_text(secret), secret)
        self.assertEqual(db.encrypt_text(token), token)
        self.assertEqual(db.decrypt_text(db.encrypt_text("")), "")

        dumped = db.dump_settings_value({"smtp": {"password": "pw"}})
        self.assertTrue(db.is_encrypted(dumped))
        self.assertEqual(db.parse_settings_value(dumped), {"smtp": {"password": "pw"}})
        self.assertEqual(db.parse_settings_value('{"legacy": true}'), {"legacy": True})
        self.assertTrue(db.credential_encryption_enabled())

        # Fallback to the existing OpenAI vault key when the generic key is absent.
        with patch.dict(os.environ, {
            "ODAI_CREDENTIAL_KEY": "",
            "ODAI_OPENAI_CREDENTIAL_KEY": self.vault_key,
        }):
            self.assertTrue(db.credential_encryption_enabled())
            fallback_token = db.encrypt_text("fallback")
            self.assertTrue(db.is_encrypted(fallback_token))
            self.assertEqual(db.decrypt_text(fallback_token), "fallback")

        # Official OpenAI storage keeps its own inner format, not a double envelope.
        with patch.dict(os.environ, {
            "ODAI_CREDENTIAL_KEY": self.vault_key,
            "ODAI_OPENAI_CREDENTIAL_KEY": self.vault_key,
            "ODAI_OPENAI_KEY_ENABLED": "1",
        }):
            stored = db.dump_credential(db.OPENAI_APP, {"api_key": "sk-official-fixture"})
            self.assertFalse(db.is_encrypted(stored))
            stored_obj = json.loads(stored)
            self.assertIn("official_key_v1", stored_obj)
            self.assertNotIn("sk-official-fixture", stored)

    def test_credential_encrypted_at_rest_and_all_readers_work(self):
        secret = "token-top-secret-9876"
        aid = db.create_account(
            "zcode",
            "encrypted-account",
            {"token": secret, "api_key": "key-top-secret"},
            {"email": "account@example.com", "site": "example.com", "base_url": "https://example.com"},
        )
        raw = self.raw_row("SELECT credential FROM accounts WHERE id=?", (aid,))["credential"]
        self.assertTrue(db.is_encrypted(raw))
        self.assertNotIn(secret, raw)
        self.assertEqual(
            db.parse_credential(raw),
            {"token": secret, "api_key": "key-top-secret"},
        )
        secret_account = db.get_account_secret(aid)
        self.assertEqual(secret_account["credential"]["token"], secret)
        account = db.get_account(aid)
        self.assertEqual(account["profile"]["email"], "account@example.com")
        self.assertIn("尾号", account["credential_hint"])
        scheduled = {item["id"]: item for item in db.scheduling_accounts()}
        self.assertIn(aid, scheduled)

        with db.db() as conn:
            conn.execute("DELETE FROM hosting_identity WHERE aid=?", (aid,))
            sharing.init(conn)
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM hosting_identity WHERE aid=?", (aid,)).fetchone()
            )
            check = _check_credential(conn, aid)
        self.assertTrue(check["passed"], check)
        self.assertNotIn(secret, json.dumps(check))

        # Admin batch check-in inference reads the encrypted credential as well.
        with db.db() as conn:
            conn.execute("DELETE FROM accounts WHERE id=?", (aid,))
        aid2 = db.create_account("zcode", "batch-encrypted", {"token": secret}, {"uid": "u2"})
        result = sharing.batch(
            {"ids": [aid2], "kind": "checkin", "mode": "enable"}, self.admin
        )
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["skipped"], [])
        with db.db() as conn:
            row = conn.execute("SELECT credential FROM accounts WHERE id=?", (aid2,)).fetchone()
            self.assertTrue(db.is_encrypted(row["credential"]))
            self.assertEqual(db.parse_credential(row["credential"])["token"], secret)

    def test_credential_decrypt_failure_returns_empty_without_500(self):
        secret = "broken-secret-value"
        aid = db.create_account("zcode", "broken", {"token": secret}, {"uid": "broken"})
        bad_cipher = "enc:v1:not-a-valid-fernet-token"
        with db.db() as conn:
            conn.execute("UPDATE accounts SET credential=? WHERE id=?", (bad_cipher, aid))
            # Corrupt the encrypted profile proxy as well; listing must still work.
            conn.execute(
                "UPDATE accounts SET profile=? WHERE id=?",
                (json.dumps({"email": "keep@example.com", "proxy_url_enc": bad_cipher}), aid),
            )
        with self.assertLogs(db.log, level=logging.WARNING) as captured:
            self.assertEqual(db.parse_credential(bad_cipher), {})
            self.assertEqual(db.parse_profile(json.dumps({"proxy_url_enc": bad_cipher})), {})
            self.assertEqual(db.get_account_secret(aid)["credential"], {})
            accounts = db.list_accounts()
        self.assertEqual([item["id"] for item in accounts], [aid])
        text = "\n".join(captured.output)
        self.assertNotIn(bad_cipher, text)
        self.assertNotIn(secret, text)

        client = TestClient(main.app, headers={
            "authorization": "Bearer " + auth.create_session(self.admin["id"])
        })
        response = client.get("/api/overview")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(bad_cipher, response.text)

    def test_settings_encrypted_sanitized_and_history_icons(self):
        db.save_settings({
            "smtp": {"enabled": True, "password": "smtp-secret-pw"},
            "auth": {
                "registration_enabled": True,
                "oauth": {"github": {
                    "enabled": True, "client_id": "cid", "client_secret": "oauth-client-secret",
                }},
            },
            "proxies": [{
                "id": "px1", "region": "美国", "port": 1080,
                "url": "socks5://proxy-user:proxy-pass@127.0.0.1:1080",
            }],
            "model_icons": {"brand:test": "app"},
        })
        raw = self.raw_row("SELECT value FROM settings WHERE key='schedule'")["value"]
        self.assertTrue(db.is_encrypted(raw))
        for secret in ("smtp-secret-pw", "oauth-client-secret", "proxy-user:proxy-pass"):
            self.assertNotIn(secret, raw)

        loaded = db.load_settings()
        self.assertEqual(loaded["smtp"]["password"], "smtp-secret-pw")
        self.assertEqual(loaded["auth"]["oauth"]["github"]["client_secret"], "oauth-client-secret")
        self.assertEqual(loaded["proxies"][0]["url"], "socks5://proxy-user:proxy-pass@127.0.0.1:1080")
        sanitized = db.sanitize_settings(loaded)
        self.assertEqual(sanitized["smtp"]["password"], "")
        self.assertTrue(sanitized["smtp"]["has_password"])
        self.assertEqual(sanitized["auth"]["oauth"]["github"]["client_secret"], "")
        self.assertTrue(sanitized["auth"]["oauth"]["github"]["has_client_secret"])
        self.assertNotIn("smtp-secret-pw", json.dumps(sanitized, ensure_ascii=False))
        self.assertNotIn("oauth-client-secret", json.dumps(sanitized, ensure_ascii=False))

        aid = db.create_account("zcode", "history-account", {"token": "t"}, {})
        with db.db() as conn:
            data = history.usage(conn, None, self.uid, None, aid, "zcode", "m")
        self.assertEqual(data.get("model_icons"), {"brand:test": "app"})

        # Legacy plaintext settings remain readable (dual-read).
        with db.db() as conn:
            conn.execute(
                "UPDATE settings SET value=? WHERE key='schedule'",
                (json.dumps({"chat_prompt": "legacy prompt", "smtp": {"password": "legacy-pw"}}),),
            )
        legacy = db.load_settings()
        self.assertEqual(legacy["chat_prompt"], "legacy prompt")
        self.assertEqual(legacy["smtp"]["password"], "legacy-pw")

    def test_redeem_codes_and_logs_encrypted_hash_lookup_and_masking(self):
        item, = platform_db.create_redeem_codes(
            {"name": "promo", "amount_od": 2, "max_uses": 2}, created_by=self.admin["id"]
        )
        code = item["code"]
        self.assertEqual(item["code"], code)
        row = self.raw_row("SELECT code, code_hash FROM redeem_codes WHERE id=?", (item["id"],))
        self.assertTrue(db.is_encrypted(row["code"]))
        self.assertNotIn(code, row["code"])
        self.assertEqual(len(row["code_hash"]), 64)
        self.assertNotEqual(row["code_hash"], code)
        self.assertEqual(row["code_hash"], db.redeem_code_hash(code))

        listed = platform_db.list_redeem_codes()
        self.assertEqual(listed[0]["code"], code)
        redeemed = platform_db.redeem_code_for_user(code, user_id=self.uid, username="enc-user")
        self.assertEqual(redeemed["code"], code)
        self.assertEqual(platform_db.get_user_balance(self.uid), 2.0)
        log_row = self.raw_row("SELECT code FROM redeem_logs ORDER BY id DESC LIMIT 1")
        self.assertTrue(db.is_encrypted(log_row["code"]))
        self.assertNotIn(code, log_row["code"])
        logs = platform_db.list_redeem_logs()
        self.assertEqual(logs[0]["code"], code)

        # max_uses=2, so the second attempt hits the per-user duplicate guard.
        with self.assertRaises(ValueError) as duplicate:
            platform_db.redeem_code_for_user(code, user_id=self.uid)
        self.assertNotIn(code, str(duplicate.exception))
        self.assertIn("已经兑换过", str(duplicate.exception))

        custom = "OD-CUSTOM-DUPLICATE-1"
        platform_db.create_redeem_codes({
            "name": "custom", "amount_od": 1, "count": 1, "code": custom,
        }, created_by=self.admin["id"])
        with self.assertRaises(ValueError) as repeated:
            platform_db.create_redeem_codes({
                "name": "custom", "amount_od": 1, "count": 1, "code": custom,
            }, created_by=self.admin["id"])
        self.assertNotIn(custom, str(repeated.exception))

    def test_legacy_plaintext_redeem_row_backfills_hash_and_ciphertext(self):
        code = "OD-LEGACY-CODE-1234"
        with db.db() as conn:
            conn.execute(
                """INSERT INTO redeem_codes(
                       code, name, amount_od, max_uses, used_count, enabled, created_at, updated_at
                   ) VALUES(?,?,?,?,0,1,'now','now')""",
                (code, "legacy", 3, 1),
            )
            code_id = conn.execute("SELECT id FROM redeem_codes WHERE code=?", (code,)).fetchone()[0]
            conn.execute(
                """INSERT INTO redeem_logs(
                       code_id, code, user_id, username, amount_od, balance_before,
                       balance_after, created_at
                   ) VALUES(?,?,?,?,3,0,0,'now')""",
                (code_id, code, self.admin["id"], "enc-admin"),
            )
        self.assertEqual(platform_db.list_redeem_logs()[0]["code"], code)
        result = platform_db.redeem_code_for_user(code, user_id=self.uid)
        self.assertEqual(result["code"], code)
        row = self.raw_row("SELECT code, code_hash FROM redeem_codes WHERE id=?", (code_id,))
        self.assertTrue(db.is_encrypted(row["code"]))
        self.assertEqual(row["code_hash"], db.redeem_code_hash(code))

    def test_profile_proxy_url_encrypted_restored_and_searchable(self):
        profile = {
            "email": "profile@example.com",
            "site": "Example.COM",
            "base_url": "https://example.com",
            "proxy_mode": "custom",
            "proxy_url": "http://proxy-user:proxy-pass@127.0.0.1:8080",
        }
        aid = db.create_account("zcode", "profile-enc", {"token": "t"}, profile)
        raw = self.raw_row("SELECT profile FROM accounts WHERE id=?", (aid,))["profile"]
        stored = json.loads(raw)
        self.assertNotIn("proxy_url", stored)
        self.assertTrue(db.is_encrypted(stored["proxy_url_enc"]))
        self.assertNotIn("proxy-pass", raw)
        with db.db() as conn:
            search = dict(conn.execute(
                """SELECT json_extract(profile,'$.email') email,
                          json_extract(profile,'$.site') site,
                          json_extract(profile,'$.base_url') base_url
                   FROM accounts WHERE id=?""", (aid,)
            ).fetchone())
        self.assertEqual(search, {
            "email": "profile@example.com",
            "site": "Example.COM",
            "base_url": "https://example.com",
        })
        secret = db.get_account_secret(aid)
        self.assertEqual(secret["profile"]["proxy_url"], profile["proxy_url"])
        self.assertNotIn("proxy_url_enc", secret["profile"])
        public = db.get_account(aid)
        self.assertNotIn("proxy_url", public["profile"])
        self.assertNotIn("proxy_url_enc", public["profile"])
        self.assertEqual(public["profile"]["email"], "profile@example.com")

        new_proxy = "socks5://new-user:new-pass@10.0.0.1:1080"
        db.update_account(aid, profile={"email": "profile@example.com", "proxy_mode": "custom",
                                        "proxy_url": new_proxy})
        raw = self.raw_row("SELECT profile FROM accounts WHERE id=?", (aid,))["profile"]
        self.assertNotIn("proxy_url\"", raw)
        self.assertNotIn("new-pass", raw)
        self.assertEqual(db.get_account_secret(aid)["profile"]["proxy_url"], new_proxy)

        db.set_official_reauth_state(aid, True, reason="token_revoked")
        raw = self.raw_row("SELECT profile FROM accounts WHERE id=?", (aid,))["profile"]
        self.assertNotIn("new-pass", raw)
        stored = json.loads(raw)
        self.assertIn("proxy_url_enc", stored)
        self.assertTrue(stored.get("official_reauth_required"))
        restored = db.get_account_secret(aid)["profile"]
        self.assertEqual(restored["proxy_url"], new_proxy)
        self.assertTrue(restored["official_reauth_required"])

    def test_migration_is_idempotent_skips_bad_rows_and_runs_on_startup(self):
        good_aid = db.create_account("zcode", "legacy-good", {"token": "placeholder-good"}, {})
        bad_aid = db.create_account("workbuddy", "legacy-bad", {"token": "placeholder-bad"}, {})
        official_aid = db.create_account("zcode", "official-placeholder", {"token": "placeholder-official"}, {})
        code = "OD-MIGRATE-CODE-1234"
        with db.db() as conn:
            conn.execute(
                "UPDATE accounts SET app='workbuddy', credential=? WHERE id=?",
                (json.dumps({"token": "legacy-secret-token"}), good_aid),
            )
            conn.execute(
                "UPDATE accounts SET profile=? WHERE id=?",
                (json.dumps({"proxy_url": "http://legacy-user:legacy-pass@127.0.0.1:1"}),
                 good_aid),
            )
            conn.execute(
                "UPDATE accounts SET credential=?, profile=? WHERE id=?",
                ('{"token":"broken-secret', json.dumps({"uid": "bad-profile"}), bad_aid),
            )
            conn.execute(
                "UPDATE accounts SET app='openai', credential=? WHERE id=?",
                (json.dumps({"official_key_v1": "already-official"}), official_aid),
            )
            conn.execute(
                "UPDATE settings SET value=? WHERE key='schedule'",
                (json.dumps({"chat_prompt": "legacy-settings-prompt",
                             "smtp": {"password": "legacy-smtp-password"}}),),
            )
            conn.execute(
                """INSERT INTO redeem_codes(
                       code, name, amount_od, max_uses, used_count, enabled, created_at, updated_at
                   ) VALUES(?,?,?,?,0,1,'now','now')""",
                (code, "legacy", 1, 1),
            )
            code_id = conn.execute("SELECT id FROM redeem_codes WHERE code=?", (code,)).fetchone()[0]
            conn.execute(
                """INSERT INTO redeem_logs(
                       code_id, code, user_id, username, amount_od, balance_before,
                       balance_after, created_at
                   ) VALUES(?,?,?,?,1,0,0,'now')""",
                (code_id, code, self.admin["id"], "enc-admin"),
            )

        with self.assertLogs(db.log, level=logging.WARNING) as captured:
            with db.db() as conn:
                stats = db.migrate_encrypt_secrets(conn)
        self.assertGreaterEqual(stats["accounts_credential"], 1)
        self.assertGreaterEqual(stats["accounts_profile"], 1)
        self.assertEqual(stats["settings"], 1)
        self.assertEqual(stats["redeem_codes"], 1)
        self.assertEqual(stats["redeem_logs"], 1)
        self.assertIn("account_credential", "\n".join(captured.output))
        self.assertNotIn("broken-secret", "\n".join(captured.output))

        raw_good = self.raw_row("SELECT credential, profile FROM accounts WHERE id=?", (good_aid,))
        self.assertTrue(db.is_encrypted(raw_good["credential"]))
        self.assertEqual(db.parse_credential(raw_good["credential"])["token"], "legacy-secret-token")
        stored_profile = json.loads(raw_good["profile"])
        self.assertNotIn("proxy_url", stored_profile)
        self.assertNotIn("legacy-pass", raw_good["profile"])
        self.assertIn("proxy_url_enc", stored_profile)

        self.assertEqual(
            self.raw_row("SELECT credential FROM accounts WHERE id=?", (bad_aid,))["credential"],
            '{"token":"broken-secret',
        )
        self.assertEqual(
            self.raw_row("SELECT credential FROM accounts WHERE id=?", (official_aid,))["credential"],
            json.dumps({"official_key_v1": "already-official"}),
        )
        settings_raw = self.raw_row("SELECT value FROM settings WHERE key='schedule'")["value"]
        self.assertTrue(db.is_encrypted(settings_raw))
        self.assertEqual(db.load_settings()["smtp"]["password"], "legacy-smtp-password")
        code_row = self.raw_row("SELECT code, code_hash FROM redeem_codes WHERE id=?", (code_id,))
        self.assertTrue(db.is_encrypted(code_row["code"]))
        self.assertEqual(code_row["code_hash"], db.redeem_code_hash(code))
        self.assertTrue(db.is_encrypted(
            self.raw_row("SELECT code FROM redeem_logs WHERE code_id=?", (code_id,))["code"]
        ))
        self.assertEqual(platform_db.redeem_code_for_user(code, user_id=self.uid)["code"], code)

        # Second pass is a no-op and does not re-encrypt ciphertexts.
        snapshot = {
            "account": tuple(self.raw_row("SELECT credential, profile FROM accounts WHERE id=?",
                                          (good_aid,))),
            "settings": self.raw_row("SELECT value FROM settings WHERE key='schedule'")["value"],
            "code": tuple(self.raw_row("SELECT code, code_hash FROM redeem_codes WHERE id=?",
                                       (code_id,))),
            "log": self.raw_row("SELECT code FROM redeem_logs WHERE code_id=?", (code_id,))["code"],
        }
        with db.db() as conn:
            again = db.migrate_encrypt_secrets(conn)
        self.assertEqual(again, {
            "accounts_credential": 0,
            "accounts_profile": 0,
            "settings": 0,
            "redeem_codes": 0,
            "redeem_logs": 0,
        })
        self.assertEqual(snapshot["account"], tuple(self.raw_row(
            "SELECT credential, profile FROM accounts WHERE id=?", (good_aid,))))
        self.assertEqual(snapshot["settings"], self.raw_row(
            "SELECT value FROM settings WHERE key='schedule'")["value"])
        self.assertEqual(snapshot["code"], tuple(self.raw_row(
            "SELECT code, code_hash FROM redeem_codes WHERE id=?", (code_id,))))
        self.assertEqual(snapshot["log"], self.raw_row(
            "SELECT code FROM redeem_logs WHERE code_id=?", (code_id,))["code"])

        # Startup entrypoints invoke the same idempotent migration.
        with db.db() as conn:
            conn.execute(
                "UPDATE accounts SET credential=? WHERE id=?",
                (json.dumps({"token": "startup-legacy"}), good_aid),
            )
            conn.execute(
                "UPDATE settings SET value=? WHERE key='schedule'",
                (json.dumps({"chat_prompt": "startup-prompt"}),),
            )
        db.init_db()
        self.assertTrue(db.is_encrypted(
            self.raw_row("SELECT credential FROM accounts WHERE id=?", (good_aid,))["credential"]
        ))
        self.assertTrue(db.is_encrypted(
            self.raw_row("SELECT value FROM settings WHERE key='schedule'")["value"]
        ))

        with db.db() as conn:
            conn.execute(
                "UPDATE accounts SET credential=? WHERE id=?",
                (json.dumps({"token": "ensure-legacy"}), good_aid),
            )
        platform_db.ensure_tables()
        self.assertTrue(db.is_encrypted(
            self.raw_row("SELECT credential FROM accounts WHERE id=?", (good_aid,))["credential"]
        ))

    def test_prompt_v2_migration_reads_and_writes_encrypted_settings(self):
        with db.db() as conn:
            conn.execute(
                "UPDATE settings SET value=? WHERE key='schedule'",
                (db.dump_settings_value({"chat_prompt": db.OLD_DEFAULT_PROMPT}),),
            )
            conn.execute("DELETE FROM settings WHERE key='prompt_v2'")
        db.init_db()
        raw = self.raw_row("SELECT value FROM settings WHERE key='schedule'")["value"]
        self.assertTrue(db.is_encrypted(raw))
        self.assertEqual(db.parse_settings_value(raw)["chat_prompt"], db.DEFAULT_PROMPT)


class NoKeyFallbackTests(EncryptionTestBase):
    key_enabled = False

    def test_no_key_falls_back_to_plaintext_without_breaking_reads(self):
        self.assertFalse(db.credential_encryption_enabled())
        secret = "local-dev-secret"
        aid = db.create_account(
            "zcode", "plain-account", {"token": secret},
            {"email": "plain@example.com", "proxy_mode": "custom",
             "proxy_url": "http://u:p@127.0.0.1:9"},
        )
        raw = self.raw_row("SELECT credential, profile FROM accounts WHERE id=?", (aid,))
        self.assertFalse(db.is_encrypted(raw["credential"]))
        self.assertEqual(json.loads(raw["credential"])["token"], secret)
        stored_profile = json.loads(raw["profile"])
        self.assertEqual(stored_profile["proxy_url"], "http://u:p@127.0.0.1:9")
        self.assertEqual(db.get_account_secret(aid)["credential"]["token"], secret)
        self.assertEqual(db.get_account_secret(aid)["profile"]["proxy_url"],
                         "http://u:p@127.0.0.1:9")

        saved = db.save_settings({
            "smtp": {"password": "plain-pw"},
            "proxies": [{"id": "px", "region": "本地", "url": "http://127.0.0.1:9"}],
        })
        self.assertEqual(saved["smtp"]["password"], "plain-pw")
        settings_raw = self.raw_row("SELECT value FROM settings WHERE key='schedule'")["value"]
        self.assertFalse(db.is_encrypted(settings_raw))
        self.assertEqual(json.loads(settings_raw)["smtp"]["password"], "plain-pw")

        item, = platform_db.create_redeem_codes(
            {"name": "plain", "amount_od": 1}, created_by=self.admin["id"]
        )
        row = self.raw_row("SELECT code, code_hash FROM redeem_codes WHERE id=?", (item["id"],))
        self.assertFalse(db.is_encrypted(row["code"]))
        self.assertEqual(row["code"], item["code"])
        self.assertEqual(len(row["code_hash"]), 64)
        self.assertEqual(platform_db.redeem_code_for_user(item["code"], user_id=self.uid)["code"],
                         item["code"])
        log_raw = self.raw_row("SELECT code FROM redeem_logs ORDER BY id DESC LIMIT 1")["code"]
        self.assertFalse(db.is_encrypted(log_raw))
        self.assertEqual(platform_db.list_redeem_logs()[0]["code"], item["code"])

        # Migration is a no-op without a vault key.
        with db.db() as conn:
            stats = db.migrate_encrypt_secrets(conn)
        self.assertEqual(set(stats.values()), {0})
        self.assertFalse(db.is_encrypted(
            self.raw_row("SELECT credential FROM accounts WHERE id=?", (aid,))["credential"]
        ))
