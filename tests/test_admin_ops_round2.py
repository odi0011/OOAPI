"""Admin operations round 2: user batch updates, redeem batches and settings history."""

import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, platform_db


class AdminOpsRound2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(
            patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db")
        )
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings(
            {"auth": {"registration_enabled": True, "require_email_verification": False}}
        )
        self.password = secrets.token_urlsafe(18)
        self.admin = auth.register_user("ops-admin", self.password)
        self.user = auth.register_user("ops-user", self.password)

    def client(self, user_id):
        client = TestClient(
            main.app,
            headers={"authorization": "Bearer " + auth.create_session(user_id)},
        )
        self.addCleanup(client.close)
        return client

    def audit_rows(self):
        with db.db() as conn:
            return [
                dict(row)
                for row in conn.execute("SELECT * FROM audit_logs ORDER BY id ASC").fetchall()
            ]

    def test_permission_boundaries(self):
        viewer_client = self.client(self.user["id"])
        # Non-superadmin with users:manage still cannot use superadmin batch endpoint.
        auth.update_user(self.user["id"], permissions=["users:manage"])
        response = viewer_client.post(
            "/api/users/batch",
            json={"ids": [self.user["id"]], "action": "enable"},
        )
        self.assertEqual(response.status_code, 403)
        # Ordinary user cannot use redeem batch-action.
        response = viewer_client.post(
            "/api/admin/redeem-codes/batch-action",
            json={"ids": [1], "action": "disable"},
        )
        self.assertEqual(response.status_code, 403)
        # Settings history needs settings:manage; rollback needs superadmin.
        response = viewer_client.get("/api/settings/history")
        self.assertEqual(response.status_code, 403)
        auth.update_user(self.user["id"], permissions=["settings:manage"])
        response = viewer_client.get("/api/settings/history")
        self.assertEqual(response.status_code, 200)
        response = viewer_client.post("/api/settings/history/1/rollback")
        self.assertEqual(response.status_code, 403)

    def test_user_batch_progress_and_audit(self):
        admin_client = self.client(self.admin["id"])
        response = admin_client.post(
            "/api/users/batch",
            json={
                "ids": [999999, self.user["id"], self.admin["id"]],
                "action": "disable",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        by_id = {item["id"]: item for item in body["results"]}
        self.assertFalse(by_id[999999]["ok"])
        self.assertTrue(by_id[self.user["id"]]["ok"])
        self.assertFalse(by_id[self.admin["id"]]["ok"])
        self.assertEqual(body["summary"]["total"], 3)
        self.assertEqual(body["summary"]["success"], 1)
        self.assertEqual(body["summary"]["failed"], 2)
        self.assertFalse(auth.get_user(self.user["id"])["enabled"])
        self.assertTrue(auth.get_user(self.admin["id"])["enabled"])

        rows = self.audit_rows()
        batch_logs = [row for row in rows if row["action"] == "user.batch_update"]
        self.assertTrue(any("ops-user" in row["summary"] for row in batch_logs))
        self.assertTrue(any("启用 开→关" in row["summary"] for row in batch_logs))
        self.assertTrue(any("共 3 项" in row["summary"] for row in batch_logs))

        # Invalid role / permissions are per-item failures, not whole-batch errors.
        response = admin_client.post(
            "/api/users/batch",
            json={"ids": [self.user["id"]], "action": "set_role", "role": "owner"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["results"][0]["ok"])
        response = admin_client.post(
            "/api/users/batch",
            json={
                "ids": [self.user["id"]],
                "action": "set_permissions",
                "permissions": ["accounts:read", "root:all"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["results"][0]["ok"])

        # Valid batch operations continue with mixed failures and apply changes.
        response = admin_client.post(
            "/api/users/batch",
            json={"ids": [self.user["id"], 888888], "action": "enable"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["ok"] for item in response.json()["results"]], [True, False]
        )
        response = admin_client.post(
            "/api/users/batch",
            json={
                "ids": [self.user["id"]],
                "action": "set_permissions",
                "permissions": ["settings:manage"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["results"][0]["ok"])
        self.assertEqual(
            auth.get_user(self.user["id"])["permissions"], ["settings:manage"]
        )

        # Upper bound.
        response = admin_client.post(
            "/api/users/batch",
            json={"ids": list(range(1, 102)), "action": "enable"},
        )
        self.assertEqual(response.status_code, 400)

        # Single PATCH self-protection and audit.
        response = admin_client.patch(
            f"/api/users/{self.admin['id']}", json={"enabled": False}
        )
        self.assertEqual(response.status_code, 400)
        response = admin_client.patch(
            f"/api/users/{self.admin['id']}", json={"role": "viewer"}
        )
        self.assertEqual(response.status_code, 400)
        target = auth.register_user("ops-target", self.password)
        response = admin_client.patch(
            f"/api/users/{target['id']}", json={"enabled": False}
        )
        self.assertEqual(response.status_code, 200, response.text)
        user_logs = [row for row in self.audit_rows() if row["action"] == "user.update"]
        self.assertTrue(
            any("ops-target" in row["summary"] and "启用 开→关" in row["summary"] for row in user_logs)
        )

        # Last enabled superadmin cannot be demoted/disabled (auth-level guard).
        with self.assertRaises(ValueError):
            auth.update_user(self.admin["id"], enabled=False)
        with self.assertRaises(ValueError):
            auth.update_user(self.admin["id"], role="viewer")

    def test_redeem_batches_filters_and_batch_actions(self):
        admin_client = self.client(self.admin["id"])
        response = admin_client.post(
            "/api/admin/redeem-codes",
            json={"amount_od": 5, "count": 2, "max_uses": 1, "batch_label": "batch-A"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        codes_a = response.json()["codes"]
        self.assertEqual({item["batch_label"] for item in codes_a}, {"batch-A"})
        response = admin_client.post(
            "/api/admin/redeem-codes",
            json={
                "amount_od": 2,
                "count": 1,
                "batch_label": "batch-B",
                "expires_at": "2000-01-01 00:00:00",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        expired_code = response.json()["codes"][0]

        viewer_client = self.client(self.user["id"])
        redeem_response = viewer_client.post(
            "/api/redeem", json={"code": codes_a[0]["code"]}
        )
        self.assertEqual(redeem_response.status_code, 200, redeem_response.text)

        used = admin_client.get(
            "/api/admin/redeem-codes?batch_label=batch-A&status=used"
        ).json()
        self.assertEqual([item["id"] for item in used["codes"]], [codes_a[0]["id"]])
        batches = {item["batch_label"]: item for item in used["batches"]}
        self.assertEqual(batches["batch-A"]["total"], 2)
        self.assertEqual(batches["batch-A"]["used"], 1)
        self.assertEqual(batches["batch-A"]["unused"], 1)
        self.assertEqual(batches["batch-A"]["expired"], 0)
        self.assertEqual(batches["batch-A"]["total_amount_od"], 10)
        self.assertEqual(used["batch_summary"], used["batches"])

        unused = admin_client.get(
            "/api/admin/redeem-codes?batch_label=batch-A&status=unused"
        ).json()
        self.assertEqual([item["id"] for item in unused["codes"]], [codes_a[1]["id"]])
        expired = admin_client.get(
            "/api/admin/redeem-codes?batch_label=batch-B&status=expired"
        ).json()
        self.assertEqual([item["id"] for item in expired["codes"]], [expired_code["id"]])
        batch_b = {item["batch_label"]: item for item in expired["batches"]}["batch-B"]
        self.assertEqual((batch_b["total"], batch_b["expired"], batch_b["unused"]), (1, 1, 1))

        response = admin_client.post(
            "/api/admin/redeem-codes/batch-action",
            json={
                "ids": [codes_a[0]["id"], codes_a[1]["id"], 999999],
                "action": "disable",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        results = {item["id"]: item for item in response.json()["results"]}
        self.assertFalse(results[codes_a[0]["id"]]["ok"])
        self.assertTrue(results[codes_a[1]["id"]]["ok"])
        self.assertFalse(results[999999]["ok"])
        self.assertFalse(platform_db.redeem_code_state(codes_a[1]["id"])["enabled"])

        response = admin_client.post(
            "/api/admin/redeem-codes/batch-action",
            json={"ids": [codes_a[0]["id"], codes_a[1]["id"]], "action": "delete"},
        )
        results = {item["id"]: item for item in response.json()["results"]}
        self.assertFalse(results[codes_a[0]["id"]]["ok"])
        self.assertTrue(results[codes_a[1]["id"]]["ok"])
        self.assertIsNotNone(platform_db.redeem_code_state(codes_a[0]["id"]))
        self.assertIsNone(platform_db.redeem_code_state(codes_a[1]["id"]))

        # Batch enable then delete by batch_label.
        response = admin_client.post(
            "/api/admin/redeem-codes",
            json={"amount_od": 1, "count": 2, "batch_label": "batch-C"},
        )
        codes_c = response.json()["codes"]
        response = admin_client.post(
            "/api/admin/redeem-codes/batch-action",
            json={"batch_label": "batch-C", "action": "disable"},
        )
        self.assertEqual(len(response.json()["results"]), 2)
        self.assertTrue(all(item["ok"] for item in response.json()["results"]))
        response = admin_client.post(
            "/api/admin/redeem-codes/batch-action",
            json={"batch_label": "batch-C", "action": "enable"},
        )
        self.assertTrue(all(item["ok"] for item in response.json()["results"]))
        response = admin_client.post(
            "/api/admin/redeem-codes/batch-action",
            json={"batch_label": "batch-C", "action": "delete"},
        )
        self.assertTrue(all(item["ok"] for item in response.json()["results"]))
        for item in codes_c:
            self.assertIsNone(platform_db.redeem_code_state(item["id"]))

        # Single endpoint also refuses deleting/disabling a used code.
        self.assertEqual(
            admin_client.delete(f"/api/admin/redeem-codes/{codes_a[0]['id']}").status_code,
            400,
        )
        self.assertEqual(
            admin_client.patch(
                f"/api/admin/redeem-codes/{codes_a[0]['id']}", json={"enabled": False}
            ).status_code,
            400,
        )

        # Audit rows never contain plaintext redeem codes.
        all_codes = [item["code"] for item in codes_a + [expired_code] + codes_c]
        raw = json.dumps(self.audit_rows(), ensure_ascii=False)
        for code in all_codes:
            self.assertNotIn(code, raw)
        redeem_batch_logs = [
            row for row in self.audit_rows() if row["action"].startswith("redeem_code_batch")
        ]
        self.assertTrue(redeem_batch_logs)

    def test_user_batch_deduplicates_ids_preserving_order(self):
        admin_client = self.client(self.admin["id"])
        response = admin_client.post(
            "/api/users/batch",
            json={
                "ids": [
                    self.user["id"],
                    999999,
                    self.user["id"],
                    999999,
                    self.user["id"],
                ],
                "action": "disable",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            [item["id"] for item in body["results"]],
            [self.user["id"], 999999],
        )
        self.assertEqual(
            [item["ok"] for item in body["results"]],
            [True, False],
        )
        self.assertEqual(body["summary"]["total"], 2)
        self.assertEqual(body["summary"]["success"], 1)
        self.assertEqual(body["summary"]["failed"], 1)
        self.assertFalse(auth.get_user(self.user["id"])["enabled"])
        batch_logs = [
            row for row in self.audit_rows() if row["action"] == "user.batch_update"
        ]
        self.assertEqual(len(batch_logs), 2)
        summary_logs = [row for row in batch_logs if row["target_id"].startswith("batch:")]
        self.assertEqual(len(summary_logs), 1)
        self.assertIn("共 2 项", summary_logs[0]["summary"])

    def test_redeem_batch_deduplicates_ids_preserving_order(self):
        admin_client = self.client(self.admin["id"])
        created = platform_db.create_redeem_codes(
            {"name": "dedup", "amount_od": 1},
            created_by=self.admin["id"],
        )
        code_id = created[0]["id"]
        response = admin_client.post(
            "/api/admin/redeem-codes/batch-action",
            json={
                "ids": [code_id, 999999, code_id, 999999, code_id],
                "action": "disable",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            [item["id"] for item in body["results"]], [code_id, 999999]
        )
        self.assertEqual(
            [item["ok"] for item in body["results"]], [True, False]
        )
        self.assertEqual(body["summary"]["total"], 2)
        self.assertEqual(body["summary"]["success"], 1)
        self.assertEqual(body["summary"]["failed"], 1)
        self.assertFalse(platform_db.redeem_code_state(code_id)["enabled"])
        per_item_logs = [
            row
            for row in self.audit_rows()
            if row["action"] == "redeem_code_batch_disable"
        ]
        self.assertEqual(len(per_item_logs), 1)
        self.assertEqual(int(per_item_logs[0]["target_id"]), code_id)
        summary_logs = [
            row
            for row in self.audit_rows()
            if row["action"] == "redeem_code_batch"
        ]
        self.assertEqual(len(summary_logs), 1)
        self.assertIn("共 2 项", summary_logs[0]["summary"])

    def test_settings_history_encrypts_snapshots_with_credential_key(self):
        vault_key = Fernet.generate_key().decode("ascii")
        with patch.dict(
            os.environ,
            {
                "ODAI_CREDENTIAL_KEY": vault_key,
                "ODAI_OPENAI_CREDENTIAL_KEY": "",
                "ODAI_OPENAI_KEY_ENABLED": "",
            },
            clear=False,
        ):
            self.assertTrue(db.credential_encryption_enabled())
            admin_client = self.client(self.admin["id"])
            response = admin_client.put(
                "/api/settings",
                json={
                    "chat_prompt": "encrypted-version-one",
                    "default_proxy": "http://proxy-user:proxy-secret@proxy.test:8080",
                    "smtp": {
                        "enabled": True,
                        "host": "smtp.test",
                        "port": 465,
                        "security": "ssl",
                        "username": "mailer",
                        "password": "enc-smtp-old",
                    },
                    "auth": {
                        "registration_enabled": True,
                        "require_email_verification": False,
                        "oauth": {
                            "github": {
                                "enabled": True,
                                "client_id": "cid-old",
                                "client_secret": "oauth-enc-old",
                            }
                        },
                    },
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            response = admin_client.put(
                "/api/settings",
                json={
                    "chat_prompt": "encrypted-version-two",
                    "smtp": {"password": "enc-smtp-new"},
                    "auth": {"oauth": {"github": {"client_secret": "oauth-enc-new"}}},
                },
            )
            self.assertEqual(response.status_code, 200, response.text)

            with db.db() as conn:
                rows = conn.execute(
                    "SELECT id, snapshot FROM settings_history ORDER BY id DESC"
                ).fetchall()
                settings_raw = conn.execute(
                    "SELECT value FROM settings WHERE key='schedule'"
                ).fetchone()["value"]
            self.assertEqual(len(rows), 2)
            self.assertTrue(db.is_encrypted(settings_raw))
            secrets_in_db = (
                "proxy-secret",
                "enc-smtp-old",
                "oauth-enc-old",
                "enc-smtp-new",
                "oauth-enc-new",
            )
            for row in rows:
                self.assertTrue(db.is_encrypted(row["snapshot"]))
                for secret in secrets_in_db:
                    self.assertNotIn(secret, row["snapshot"])

            newest_id = int(rows[0]["id"])
            response = admin_client.post(
                f"/api/settings/history/{newest_id}/rollback"
            )
            self.assertEqual(response.status_code, 200, response.text)
            restored = db.load_settings()
            self.assertEqual(restored["chat_prompt"], "encrypted-version-one")
            self.assertEqual(
                restored["default_proxy"],
                "http://proxy-user:proxy-secret@proxy.test:8080",
            )
            self.assertEqual(restored["smtp"]["password"], "enc-smtp-new")
            self.assertEqual(
                restored["auth"]["oauth"]["github"]["client_secret"],
                "oauth-enc-new",
            )

            # Legacy plaintext snapshots remain readable while encryption is on.
            with db.db() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO settings_history(
                        actor_id, actor, action, changed_fields, snapshot, created_at
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (
                        self.admin["id"],
                        self.admin["username"],
                        "update",
                        json.dumps(["chat_prompt"]),
                        json.dumps({"chat_prompt": "legacy-plaintext"}),
                        db.now_str(),
                    ),
                )
                legacy_id = int(cur.lastrowid)
            response = admin_client.post(
                f"/api/settings/history/{legacy_id}/rollback"
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(db.load_settings()["chat_prompt"], "legacy-plaintext")

    def test_settings_history_rollback_preserves_secrets(self):
        admin_client = self.client(self.admin["id"])
        response = admin_client.put(
            "/api/settings",
            json={
                "chat_prompt": "version-one",
                "smtp": {
                    "enabled": True,
                    "host": "smtp.test",
                    "port": 465,
                    "security": "ssl",
                    "username": "mailer",
                    "password": "smtp-old",
                },
                "auth": {
                    "registration_enabled": True,
                    "require_email_verification": False,
                    "oauth": {
                        "github": {
                            "enabled": True,
                            "client_id": "cid-old",
                            "client_secret": "oauth-old",
                        }
                    },
                },
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = admin_client.put(
            "/api/settings",
            json={
                "chat_prompt": "version-two",
                "smtp": {"password": "smtp-new"},
                "auth": {"oauth": {"github": {"client_secret": "oauth-new"}}},
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

        history = admin_client.get("/api/settings/history").json()["history"]
        self.assertEqual(len(history), 2)
        newest = history[0]
        self.assertEqual(newest["actor"], "ops-admin")
        self.assertTrue(newest["created_at"])
        self.assertIn("chat_prompt", newest["changed_fields"])
        self.assertIn("smtp.password", newest["changed_fields"])

        with db.db() as conn:
            snapshots = " ".join(
                row["snapshot"]
                for row in conn.execute("SELECT snapshot FROM settings_history").fetchall()
            )
        for secret in ("smtp-old", "oauth-old", "smtp-new", "oauth-new"):
            self.assertNotIn(secret, snapshots)

        response = admin_client.post(
            f"/api/settings/history/{newest['id']}/rollback"
        )
        self.assertEqual(response.status_code, 200, response.text)
        restored = response.json()["settings"]
        self.assertEqual(restored["chat_prompt"], "version-one")
        current = db.load_settings()
        self.assertEqual(current["chat_prompt"], "version-one")
        self.assertEqual(current["smtp"]["password"], "smtp-new")
        self.assertEqual(current["smtp"]["host"], "smtp.test")
        self.assertEqual(
            current["auth"]["oauth"]["github"]["client_secret"], "oauth-new"
        )
        history_after = admin_client.get("/api/settings/history").json()["history"]
        self.assertEqual(history_after[0]["action"], "rollback")
        self.assertEqual(history_after[0]["rollback_of"], newest["id"])
        self.assertTrue(
            any(row["action"] == "settings.rollback" for row in self.audit_rows())
        )

        self.assertEqual(
            admin_client.post("/api/settings/history/999999/rollback").status_code, 404
        )
        with db.db() as conn:
            conn.execute(
                "UPDATE settings_history SET snapshot='not-json' WHERE id=?",
                (history[-1]["id"],),
            )
        self.assertEqual(
            admin_client.post(
                f"/api/settings/history/{history[-1]['id']}/rollback"
            ).status_code,
            400,
        )

    def test_settings_history_retention(self):
        admin_client = self.client(self.admin["id"])
        for index in range(55):
            response = admin_client.put(
                "/api/settings", json={"test_description": f"round-{index}"}
            )
            self.assertEqual(response.status_code, 200, response.text)
        with db.db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM settings_history").fetchone()[0]
        self.assertEqual(count, 50)
        history = admin_client.get("/api/settings/history?limit=100").json()["history"]
        self.assertEqual(len(history), 50)


if __name__ == "__main__":
    unittest.main()
