"""Regression tests for post-update audit fixes."""

import os
import secrets
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, platform_db, scheduler, sharing


class AuditFixesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db"))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        self.password = secrets.token_urlsafe(16)
        self.admin = auth.register_user("audit-admin", self.password)

    def test_head_index_and_spa_routes_return_200(self):
        client = TestClient(main.app)
        for path in ("/", "/accounts", "/hosting", "/admin/accounts", "/start"):
            r = client.head(path)
            self.assertEqual(r.status_code, 200, f"HEAD {path} returned {r.status_code}")

    def test_healthz_redacts_checks_for_external_unauthenticated_proxy_callers(self):
        client = TestClient(main.app)
        with patch.dict(os.environ, {"ODAI_LOCAL_NGINX": "1"}):
            # External unauthenticated request via nginx gets status only
            ext = client.get("/healthz", headers={"x-forwarded-for": "203.0.113.10"})
            self.assertIn(ext.status_code, (200, 503))
            self.assertEqual(set(ext.json().keys()), {"status"})

            # Loopback request via nginx still gets full checks
            local = client.get("/healthz", headers={"x-forwarded-for": "127.0.0.1"})
            self.assertIn("checks", local.json())

            # Authenticated superadmin gets full checks even from external IP
            tok = auth.create_session(self.admin["id"])
            try:
                adm = client.get(
                    "/healthz",
                    headers={"x-forwarded-for": "203.0.113.10", "authorization": f"Bearer {tok}"},
                )
                self.assertIn("checks", adm.json())
            finally:
                auth.delete_session(tok)

    def test_image_slot_skips_reauth_backoff_accounts(self):
        fake_account = {
            "id": 99,
            "app": db.OPENAI_APP,
            "profile": {"official_auth_mode": "chatgpt_oauth"},
            "rules": {"image": {"enabled": True, "interval": 1, "model": "gpt-image-1", "prompt": "hi"}},
        }
        now = datetime(2026, 12, 28, 10, 0, 0)
        with patch.object(db, "reauth_backoff_active", return_value=True) as mock_backoff, \
             patch.object(db, "official_keys_enabled", return_value=True) as mock_vault, \
             patch.object(db, "claim_schedule_mark") as mock_claim:
            scheduler._image_slot(fake_account, now, settings={})
            mock_backoff.assert_called_once_with(99)
            mock_vault.assert_not_called()
            mock_claim.assert_not_called()

    def test_fast_hosting_log_facets_preserve_live_and_deleted_entities(self):
        aid = db.create_account("zcode", "FastAcct", {}, {"uid": "fast-1"})
        gid = gateway_db.create_group({"name": "FastGroup", "members": [{"account_id": aid}]})["id"]
        platform_db.adjust_user_balance(self.admin["id"], 20)
        key = gateway_db.create_gateway_key(self.admin["id"], {"group_id": gid, "name": "k"})[0]
        gateway_db.record_usage(
            request_id="req-fast-1",
            key_id=key["id"],
            user_id=self.admin["id"],
            group_id=gid,
            account_id=aid,
            protocol="openai",
            model="fast-model",
            prompt_tokens=10,
            completion_tokens=5,
            cost_od=0.1,
            status_code=200,
        )
        # Verify facets while entities live
        res = sharing.overview(manage=False, page=1, user=self.admin)
        facets = res["log_facets"]
        self.assertEqual([u["username"] for u in facets["users"]], ["audit-admin"])
        self.assertEqual([g["name"] for g in facets["groups"]], ["FastGroup"])
        self.assertEqual([m["model"] for m in facets["models"]], ["fast-model"])

        # Delete account and group; archived names must still appear in facets
        db.delete_account(aid)
        gateway_db.delete_group(gid)
        res2 = sharing.overview(manage=False, page=1, user=self.admin)
        facets2 = res2["log_facets"]
        self.assertIn("FastAcct", [a["name"] for a in facets2["accounts"]])
        self.assertIn("FastGroup", [g["name"] for g in facets2["groups"]])


if __name__ == "__main__":
    unittest.main()
