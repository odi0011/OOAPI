"""Tests for automatic gateway duplicate-prefix path normalization (e.g. /v1/v1/messages)."""
from __future__ import annotations

import pathlib
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_api, gateway_billing, gateway_db, main, platform_db


class GatewayDuplicatePrefixCompatTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = pathlib.Path(self._tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = auth.register_user("path_admin", "AdminPass123!")
        self.group = gateway_db.create_group({
            "name": "path-pool",
            "visibility": "public",
            "allowed_models": ["deepseek-flash"],
            "members": [],
        })
        self.key, self.raw_key = gateway_db.create_gateway_key(
            self.admin["id"],
            {"group_id": self.group["id"], "name": "path-key"},
        )
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def test_normalize_gateway_subpath_matrix(self):
        cases = [
            ("/v1/messages", "/v1", False, ("/messages", False, True)),
            ("/v1/v1/messages", "/v1", False, ("/messages", False, True)),
            ("/v1/chat/completions", "/v1", False, ("/chat/completions", False, True)),
            ("/v1/responses", "/v1", False, ("/responses", False, True)),
            ("/v1/responses/compact", "/v1", False, ("/responses/compact", False, True)),
            ("/v1/models", "/v1", False, ("/models", False, True)),
            ("/v1/files", "/v1", False, ("/files", False, True)),
            ("/v1/images/generations", "/v1", False, ("/images/generations", False, True)),
            ("/v1beta/models/gemini-2.5:generateContent", "/v1", False, ("/models/gemini-2.5:generateContent", True, True)),
            ("/v1beta/models/gemini-2.5:streamGenerateContent", "/v1", True, ("/models/gemini-2.5:streamGenerateContent", True, True)),
            ("/v1/messages", "/custom/v1", False, ("/messages", False, True)),
            ("/custom/v1/messages", "/custom/v1", False, ("/messages", False, True)),
            ("/v1/messages", "/custom", False, ("/messages", False, True)),
            # Unknown endpoints must stay untouched and still 404
            ("/v1/completions", "/v1", False, ("/v1/completions", False, False)),
            ("/v1/unknown", "/v1", False, ("/v1/unknown", False, False)),
            # /v1beta must not unlock /images/generations
            ("/v1beta/images/generations", "/v1", False, ("/v1beta/images/generations", False, False)),
        ]
        for sub, prefix, beta, expected in cases:
            with self.subTest(sub=sub, prefix=prefix, beta=beta):
                self.assertEqual(gateway_api._normalize_gateway_subpath(sub, prefix, beta_alias=beta), expected)

    def test_billing_route_accepts_duplicate_prefix(self):
        self.assertEqual(gateway_billing.match_billing_route("/v1/v1/user/balance", "/v1"), "deepseek_balance")
        self.assertEqual(gateway_billing.match_billing_route("/v1/v1/usage", "/v1"), "sub2api_usage")
        self.assertEqual(gateway_billing.match_billing_route("/v1/v1/usage/token", "/v1"), "newapi_token")
        self.assertEqual(gateway_billing.match_billing_route("/custom/v1/v1/usage", "/custom/v1"), "sub2api_usage")
        self.assertIsNone(gateway_billing.match_billing_route("/v1/v1/not-a-billing-route", "/v1"))

    def test_http_double_prefix_models_messages_and_billing_auto_correct(self):
        # GET /v1/v1/models succeeds instead of 404
        r_models = self.client.get("/v1/v1/models", headers={"Authorization": f"Bearer {self.raw_key}"})
        self.assertEqual(r_models.status_code, 200, r_models.text)
        self.assertEqual(r_models.json()["object"], "list")

        # GET /v1/v1/user/balance succeeds instead of 404
        r_bal = self.client.get("/v1/v1/user/balance", headers={"Authorization": f"Bearer {self.raw_key}"})
        self.assertEqual(r_bal.status_code, 200, r_bal.text)
        self.assertIn("balance_infos", r_bal.json())

        # POST /v1/v1/messages routes into Claude protocol handler (not 404 端点不存在!)
        r_msg = self.client.post(
            "/v1/v1/messages",
            headers={"x-api-key": self.raw_key, "anthropic-version": "2023-06-01"},
            json={"model": "deepseek-flash", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertNotEqual(r_msg.status_code, 404, r_msg.text)
        self.assertEqual(r_msg.json().get("type"), "error")

        # POST /v1//messages with double slash also routes into Claude protocol handler
        r_slash = self.client.post(
            "/v1//messages",
            headers={"x-api-key": self.raw_key, "anthropic-version": "2023-06-01"},
            json={"model": "deepseek-flash", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertNotEqual(r_slash.status_code, 404, r_slash.text)
        self.assertEqual(r_slash.json().get("type"), "error")

        # Both normalized requests were logged as Claude protocol on /v1/messages
        logs = gateway_db.list_usage_logs(user_id=self.admin["id"])
        claude_logs = [row for row in logs if row["protocol"] == "claude" and row["endpoint"] == "/v1/messages"]
        self.assertGreaterEqual(len(claude_logs), 2)

        # Unknown /v1/v1/completions still returns 404
        r_bad = self.client.post(
            "/v1/v1/completions",
            headers={"Authorization": f"Bearer {self.raw_key}"},
            json={"model": "deepseek-flash", "prompt": "hi"},
        )
        self.assertEqual(r_bad.status_code, 404, r_bad.text)


if __name__ == "__main__":
    unittest.main()
