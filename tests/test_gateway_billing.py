import pathlib
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, chat, db, gateway_db, main, platform_db, reconciliation


class GatewayBillingEndpointsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = pathlib.Path(self._tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        self.admin = auth.register_user("bill_admin", "AdminPass123!")
        self.user = auth.register_user("bill_user", "UserPass123!")
        platform_db.adjust_user_balance(self.user["id"], 25.5)

        self.group = gateway_db.create_group({
            "name": "折扣分组",
            "visibility": "public",
            "price_factor": 0.35,
            "allowed_models": ["deepseek-flash", "hy4.1-flash"],
            "members": [],
        })
        self.free_group = gateway_db.create_group({
            "name": "零倍率免费组",
            "visibility": "public",
            "price_factor": 0.0,
            "members": [],
        })
        self.key, self.raw_key = gateway_db.create_gateway_key(
            self.user["id"],
            {
                "group_id": self.group["id"],
                "name": "主用 Key",
                "smart_adapt": True,
                "quota_limit_od": 0,
            },
        )
        # Record a completed usage call to verify usage counters, reconciliation delta & spend math
        gateway_db.record_usage(
            key_id=self.key["id"],
            user_id=self.user["id"],
            group_id=self.group["id"],
            account_id=None,
            protocol="claude",
            model="hy4.1-flash",
            prompt_tokens=1000,
            completion_tokens=200,
            cache_read_tokens=600,
            cache_write_tokens=100,
            cost_od=1.5,
            status_code=200,
        )
        # Note: record_usage deducts 1.5 from user balance -> 24.0 remaining, key used_od -> 1.5
        self.client = TestClient(main.app)
        self.headers = {"Authorization": f"Bearer {self.raw_key}"}

    def test_limits_only_preserves_active_caps_and_billing(self):
        from app import gateway_router as router
        with (patch.object(gateway_db, "get_key_spend", wraps=gateway_db.get_key_spend) as key_spend,
              patch.object(gateway_db, "get_group_spend", wraps=gateway_db.get_group_spend) as group_spend):
            info = router._precheck_gateway_request(self.raw_key, client_ip="", settings={})
            self.assertEqual(info["used_od"], 1.5)
            key_spend.assert_not_called()
            group_spend.assert_not_called()
            bill = router.authenticate_gateway_key(self.raw_key, client_ip="", settings={})
            self.assertEqual((bill["daily_used_od"], bill["group_weekly_used_od"]), (1.5, 1.5))
        for table, row, field, expected in (
            ("account_groups", self.group, "weekly_limit_od", "group_weekly_limit_exceeded"),
            ("gateway_keys", self.key, "daily_limit_od", "daily_limit_exceeded"),
        ):
            with db.db() as conn:
                conn.execute(f"UPDATE {table} SET {field}=1 WHERE id=?", (row["id"],))
            with self.assertRaises(router.GatewayError) as err:
                router._precheck_gateway_request(self.raw_key, client_ip="", settings={})
            self.assertEqual(err.exception.code, expected)

    def test_activity_projection_scoped_and_redacted(self):
        from app import platform_api
        from fastapi import HTTPException
        rows = platform_api.log_activity(False, self.user)["usage_logs"]
        full = gateway_db.list_usage_logs(user_id=self.user["id"], is_superadmin=False)[0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], {k: full[k] for k in rows[0]})
        self.assertTrue({"model", "group_name", "key_name", "cost_od"} <= rows[0].keys())
        self.assertFalse({"price_snapshot", "client", "avatar", "account_name", "icon_app"} & rows[0].keys())
        self.assertEqual(platform_api.log_activity(False, self.admin)["usage_logs"], [])
        self.assertEqual(len(platform_api.log_activity(True, self.admin)["usage_logs"]), 1)
        with self.assertRaises(HTTPException) as err:
            platform_api.log_activity(True, self.user)
        self.assertEqual(err.exception.status_code, 403)

    def test_deepseek_user_balance_root_and_prefixed(self):
        for path in ("/user/balance", "/v1/user/balance"):
            with self.subTest(path=path):
                res = self.client.get(path, headers=self.headers)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.headers.get("cache-control"), "no-store")
                body = res.json()
                self.assertTrue(body["is_available"])
                self.assertEqual(body["balance_infos"][0]["currency"], "USD")
                self.assertEqual(body["balance_infos"][0]["total_balance"], "24.00")
                self.assertAlmostEqual(body["balance"], 24.0, places=6)
                self.assertAlmostEqual(body["account_balance_od"], 24.0, places=6)
                self.assertAlmostEqual(body["rate_multiplier"], 0.35, places=6)
                self.assertAlmostEqual(body["price_factor"], 0.35, places=6)
                self.assertEqual(body["group"]["name"], "折扣分组")
                self.assertAlmostEqual(body["group"]["rate_multiplier"], 0.35, places=6)
                self.assertEqual(body["group_ratio"], {"折扣分组": 0.35})

    def test_sub2api_usage_and_billing_and_reconciliation_compat(self):
        for path in ("/v1/usage", "/v1/sub2api/billing", "/v1/balance"):
            with self.subTest(path=path):
                res = self.client.get(path, headers=self.headers)
                self.assertEqual(res.status_code, 200, res.text)
                body = res.json()
                self.assertTrue(body["is_active"])
                self.assertEqual(body["unit"], "USD")
                self.assertAlmostEqual(body["balance"], 24.0, places=6)
                self.assertAlmostEqual(body["remaining"], 24.0, places=6)
                self.assertAlmostEqual(body["used"], 1.5, places=6)
                self.assertAlmostEqual(body["rate_multiplier"], 0.35, places=6)
                self.assertAlmostEqual(body["price_factor"], 0.35, places=6)
                self.assertEqual(body["group"]["id"], self.group["id"])
                self.assertEqual(body["group"]["name"], "折扣分组")
                self.assertEqual(body["usage"]["total"]["requests"], 1)
                self.assertEqual(body["usage"]["total"]["input_tokens"], 300)  # 1000 - 600 - 100
                self.assertEqual(body["usage"]["total"]["output_tokens"], 200)
                self.assertEqual(body["usage"]["total"]["cache_read_tokens"], 600)
                self.assertEqual(body["usage"]["total"]["cache_creation_tokens"], 100)
                self.assertAlmostEqual(body["usage"]["total"]["actual_cost"], 1.5, places=6)

                # Verify ODAI's own relay key meta scanner reads both balance & multiplier
                scanned = chat._scan_key_meta(body)
                self.assertAlmostEqual(scanned["values"]["balance"], 24.0, places=6)
                self.assertAlmostEqual(scanned["multiplier"], 0.35, places=6)

        # Verify Sub2API counter_delta reconciliation works on consecutive /v1/usage snapshots
        before = self.client.get("/v1/usage", headers=self.headers).json()["usage"]["total"]
        gateway_db.record_usage(
            key_id=self.key["id"],
            user_id=self.user["id"],
            group_id=self.group["id"],
            account_id=None,
            protocol="openai",
            model="deepseek-flash",
            prompt_tokens=500,
            completion_tokens=80,
            cache_read_tokens=200,
            cache_write_tokens=50,
            cost_od=0.25,
            status_code=200,
        )
        after = self.client.get("/v1/usage", headers=self.headers).json()["usage"]["total"]
        row = {
            "prompt_tokens": 500,
            "completion_tokens": 80,
            "cache_read_tokens": 200,
            "cache_write_tokens": 50,
        }
        delta_res = reconciliation.counter_delta(row, before, after)
        self.assertIsNotNone(delta_res)
        self.assertAlmostEqual(float(delta_res[0]), 0.25, places=6)

    def test_newapi_token_usage_with_and_without_trailing_slash(self):
        for path in ("/api/usage/token", "/api/usage/token/", "/v1/usage/token"):
            with self.subTest(path=path):
                res = self.client.get(path, headers=self.headers)
                self.assertEqual(res.status_code, 200, res.text)
                body = res.json()
                self.assertTrue(body["code"])
                data = body["data"]
                self.assertEqual(data["object"], "token_usage")
                self.assertEqual(data["name"], "主用 Key")
                self.assertEqual(data["quota_per_unit"], 500_000)
                self.assertEqual(data["total_available"], 24 * 500_000)
                self.assertEqual(data["total_used"], int(1.5 * 500_000))
                self.assertEqual(data["total_granted"], data["total_available"] + data["total_used"])
                self.assertFalse(data["unlimited_quota"])
                self.assertTrue(data["model_limits_enabled"])
                self.assertEqual(data["model_limits"], {"deepseek-flash": True, "hy4.1-flash": True})
                self.assertEqual(data["group"], "折扣分组")
                self.assertAlmostEqual(data["rate_multiplier"], 0.35, places=6)
                self.assertEqual(data["group_ratio"], {"折扣分组": 0.35})

                # ODAI's own relay key meta scanner extracts balance & multiplier directly from /api/usage/token/
                scanned = chat._scan_key_meta(body)
                self.assertAlmostEqual(scanned["values"]["balance"], 24.0, places=6)
                self.assertAlmostEqual(scanned["multiplier"], 0.35, places=6)

    def test_openai_dashboard_billing_subscription_usage_and_credit_grants(self):
        for base in ("", "/v1"):
            sub = self.client.get(f"{base}/dashboard/billing/subscription", headers=self.headers)
            use = self.client.get(f"{base}/dashboard/billing/usage?start_date=2026-12-01&end_date=2026-12-31", headers=self.headers)
            cg = self.client.get(f"{base}/dashboard/billing/credit_grants", headers=self.headers)
            self.assertEqual(sub.status_code, 200, sub.text)
            self.assertEqual(use.status_code, 200, use.text)
            self.assertEqual(cg.status_code, 200, cg.text)

            s_body = sub.json()
            u_body = use.json()
            c_body = cg.json()
            # Classic OpenAI/One-API client calculation: remaining = hard_limit_usd - total_usage / 100
            computed_remaining = s_body["hard_limit_usd"] - (u_body["total_usage"] / 100.0)
            self.assertAlmostEqual(computed_remaining, 24.0, places=6)
            self.assertAlmostEqual(s_body["rate_multiplier"], 0.35, places=6)
            self.assertAlmostEqual(u_body["rate_multiplier"], 0.35, places=6)
            self.assertAlmostEqual(c_body["total_available"], 24.0, places=6)
            self.assertAlmostEqual(c_body["rate_multiplier"], 0.35, places=6)

    def test_zero_price_factor_and_key_quota_cap_and_zero_balance(self):
        # Free group (price_factor = 0.0) must NOT fall back to 1.0
        _, free_raw = gateway_db.create_gateway_key(
            self.user["id"],
            {"group_id": self.free_group["id"], "name": "免费组 Key", "quota_limit_od": 5.0},
        )
        res = self.client.get("/v1/usage", headers={"Authorization": f"Bearer {free_raw}"})
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["rate_multiplier"], 0.0)
        self.assertEqual(body["price_factor"], 0.0)
        self.assertEqual(body["group"]["rate_multiplier"], 0.0)
        # Account balance is 24.0, but key quota cap is 5.0 -> effective remaining is 5.0, account_balance is 24.0
        self.assertAlmostEqual(body["account_balance"], 24.0, places=6)
        self.assertAlmostEqual(body["remaining"], 5.0, places=6)
        self.assertFalse(body["unlimited_quota"])

        # Zero-balance user must STILL get 200 OK (not 402!) with is_available=False and 0.00 balance
        zero_user = auth.register_user("zero_bal_user", "ZeroPass123!")
        _, zero_raw = gateway_db.create_gateway_key(
            zero_user["id"],
            {"group_id": self.group["id"], "name": "零余额 Key"},
        )
        z_ds = self.client.get("/user/balance", headers={"Authorization": f"Bearer {zero_raw}"})
        self.assertEqual(z_ds.status_code, 200, z_ds.text)
        self.assertFalse(z_ds.json()["is_available"])
        self.assertEqual(z_ds.json()["balance_infos"][0]["total_balance"], "0.00")
        self.assertAlmostEqual(z_ds.json()["rate_multiplier"], 0.35, places=6)

    def test_auth_errors_method_and_cors_and_custom_prefix(self):
        # Missing & invalid key -> 401
        self.assertEqual(self.client.get("/user/balance").status_code, 401)
        self.assertEqual(self.client.get("/v1/usage", headers={"Authorization": "Bearer sk-od-invalid"}).status_code, 401)
        r_new = self.client.get("/api/usage/token", headers={"Authorization": "Bearer sk-od-invalid"})
        self.assertEqual(r_new.status_code, 401)
        self.assertFalse(r_new.json()["code"])

        # x-api-key header also works
        self.assertEqual(self.client.get("/v1/usage", headers={"x-api-key": self.raw_key}).status_code, 200)

        # POST -> 405 Method Not Allowed
        self.assertEqual(self.client.post("/v1/usage", headers=self.headers).status_code, 405)

        # OPTIONS CORS preflight -> 204
        opt = self.client.options("/user/balance", headers={"Origin": "https://example.com"})
        self.assertEqual(opt.status_code, 204)
        self.assertEqual(opt.headers.get("access-control-allow-origin"), "*")

        # Disabled key -> 403
        gateway_db.update_gateway_key(self.key["id"], {"enabled": False}, user_id=self.user["id"])
        self.assertEqual(self.client.get("/v1/usage", headers=self.headers).status_code, 403)
        gateway_db.update_gateway_key(self.key["id"], {"enabled": True}, user_id=self.user["id"])

        # Custom api_prefix works for both prefixed and root-level billing routes
        cur = db.load_settings()
        cur.setdefault("gateway", {})["api_prefix"] = "/custom/v1"
        db.save_settings(cur)
        self.assertEqual(self.client.get("/custom/v1/usage", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get("/user/balance", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get("/api/usage/token/", headers=self.headers).status_code, 200)

        # Existing console /api/status and /api/pricing remain protected (401 without session cookie)
        self.assertEqual(self.client.get("/api/status", headers=self.headers).status_code, 401)
        self.assertEqual(self.client.get("/api/pricing", headers=self.headers).status_code, 401)
