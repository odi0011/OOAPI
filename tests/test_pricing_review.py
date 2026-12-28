"""Local pricing review scenarios: rates, factors, preferences, guards and precision."""

from __future__ import annotations

import json
import math
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app import (
    auth,
    chat,
    db,
    gateway_db,
    gateway_router as router,
    platform_db,
    pricing,
    route_modes,
)


class PricingReviewBase(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=self.scratch, DB_PATH=self.scratch / "pricing.db"))
        self.enterContext(patch.object(router, "health_tracker", router.HealthTracker()))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.object(chat, "_models_generation", {}))
        self.enterContext(patch.object(chat, "_official_models_cache", {}))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        self.uid = auth.register_user("pricing-user", "pricing-pass-123")["id"]
        self.aid = db.create_account("workbuddy_ai", "pricing-account", {}, {})
        self.gid = gateway_db.create_group({
            "name": "pricing-group",
            "price_factor": 1.0,
            "members": [{"account_id": self.aid}],
        })["id"]


class PricingScenarioTests(PricingReviewBase):
    def test_normal_sale_cost_market_and_factor(self):
        gateway_db.upsert_model_price_override(
            "review-model",
            {"input_per_m": 2, "output_per_m": 8, "cache_read_per_m": 0.2, "cache_write_per_m": 3},
        )
        gateway_db.update_group(self.gid, {"price_factor": 0.5})
        quote = pricing.request_tariff(self.gid, "review-model", None)
        self.assertEqual(quote["factor"], 0.5)
        self.assertEqual(quote["market"]["input_per_m"], 2.0)
        self.assertEqual(quote["market"]["output_per_m"], 8.0)
        self.assertEqual(quote["sale"], {
            "input_per_m": 1.0, "output_per_m": 4.0,
            "cache_read_per_m": 0.1, "cache_write_per_m": 1.5,
        })
        cfg = platform_db.save_account_billing(self.aid, {"mode": "balance", "units": 100, "amount": 80})
        bill = pricing.calculate_request_billing(
            self.gid, self.aid, "review-model",
            prompt_tokens=1_000_000, completion_tokens=100_000,
            cache_read_tokens=500_000, cache_write_tokens=100_000,
            upstream_credits=10, cost_config=cfg,
        )
        self.assertAlmostEqual(bill["sale_cost_od"], 1.0, places=8)
        self.assertAlmostEqual(bill["upstream_cost_od"], 8.0, places=8)
        self.assertAlmostEqual(bill["profit_od"], -7.0, places=8)
        snap = bill["price_snapshot"]
        self.assertEqual(snap["factor"], 0.5)
        self.assertEqual(snap["sale"]["input_per_m"], 1.0)
        self.assertEqual(snap["market"]["input_per_m"], 2.0)
        self.assertTrue(snap["meter"]["known"])

    def test_factor_amplify_shrink_zero_and_invalid_legacy(self):
        gateway_db.upsert_model_price_override(
            "review-model", {"input_per_m": 4, "output_per_m": 10}
        )
        gateway_db.update_group(self.gid, {"price_factor": 1.5})
        self.assertEqual(pricing.request_tariff(self.gid, "review-model", None)["sale"]["input_per_m"], 6)
        gateway_db.update_group(self.gid, {"price_factor": 0.25})
        self.assertEqual(pricing.request_tariff(self.gid, "review-model", None)["sale"]["input_per_m"], 1)
        gateway_db.update_group(self.gid, {"price_factor": 0})
        zero = pricing.request_tariff(self.gid, "review-model", None)
        self.assertEqual(zero["factor"], 0)
        self.assertEqual(zero["sale"], {
            "input_per_m": 0.0, "output_per_m": 0.0,
            "cache_read_per_m": 0.0, "cache_write_per_m": 0.0,
        })

        # Legacy/corrupt stored factors: negative/nonfinite fall back to 1, oversized clamps to 1000.
        with db.db() as conn:
            conn.execute("UPDATE account_groups SET price_factor=? WHERE id=?", (-2, self.gid))
        with self.assertLogs("app.gateway_db", level="WARNING"):
            self.assertEqual(gateway_db.get_group(self.gid)["price_factor"], 1.0)
            with self.assertLogs("app.gateway_db", level="WARNING"):
                legacy = pricing.request_tariff(self.gid, "review-model", None)
        self.assertEqual(legacy["factor"], 1.0)
        self.assertTrue(legacy.get("warnings"))
        for bad in ("NaN", float("inf"), "not-a-number"):
            with db.db() as conn:
                conn.execute("UPDATE account_groups SET price_factor=? WHERE id=?", (bad, self.gid))
            with self.assertLogs("app.gateway_db", level="WARNING"):
                self.assertEqual(pricing.request_tariff(self.gid, "review-model", None)["factor"], 1.0)
        with db.db() as conn:
            conn.execute("UPDATE account_groups SET price_factor=? WHERE id=?", (999999, self.gid))
        with self.assertLogs("app.gateway_db", level="WARNING"):
            self.assertEqual(pricing.request_tariff(self.gid, "review-model", None)["factor"], 1000.0)
        # Explicit zero remains a valid free group.
        with db.db() as conn:
            conn.execute("UPDATE account_groups SET price_factor=? WHERE id=?", (0, self.gid))
        self.assertEqual(pricing.request_tariff(self.gid, "review-model", None)["sale"]["input_per_m"], 0.0)

    def test_admin_validation_rejects_bad_factor_and_price(self):
        for factor in (-0.01, 1000.000001, 1.1234567, float("nan"), float("inf"), True, "1"):
            with self.subTest(factor=factor):
                with self.assertRaises(ValueError):
                    gateway_db.update_group(self.gid, {"price_factor": factor})
        for factor in (0, 0.5, 1000):
            self.assertEqual(gateway_db.update_group(self.gid, {"price_factor": factor})["price_factor"], factor)
        for bad in (-1, float("nan"), float("inf"), True, 1_000_000_001):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    gateway_db.upsert_model_price_override(
                        "bad-model", {"input_per_m": bad, "output_per_m": 1}
                    )
        with self.assertRaises(ValueError):
            gateway_db.upsert_model_price_override(
                "bad-model", {"input_per_m": 1, "output_per_m": 1, "context_window": -5}
            )

    def test_negative_price_rows_and_frozen_quotes_are_clamped(self):
        with db.db() as conn:
            conn.execute(
                """INSERT INTO model_prices(
                    model_id, provider, input_per_m, output_per_m, cache_read_per_m,
                    cache_write_per_m, context_window, max_output, source, is_override, updated_at
                ) VALUES('legacy-negative','x',-5,-10,-1,-2,0,0,'manual',1,'2026-01-01 00:00:00')"""
            )
        with self.assertLogs("app.pricing", level="WARNING"):
            resolved = pricing.resolve_model_price("legacy-negative")
        self.assertEqual(resolved["input_per_m"], 0.0)
        self.assertTrue(resolved.get("_warnings"))
        with self.assertLogs("app.gateway_db", level="WARNING"):
            listed = gateway_db.list_model_prices(search="legacy-negative")["items"][0]
        self.assertEqual(listed["input_per_m"], 0.0)
        self.assertTrue(listed.get("price_sanitized"))
        quote = pricing.tariff("legacy-negative", 1)
        self.assertEqual(sum(quote["sale"].values()), 0)
        self.assertTrue(quote.get("warnings"))
        frozen = {
            "version": 2, "factor": -3,
            "market": {"input_per_m": -1, "output_per_m": float("nan")},
            "sale": {"input_per_m": -2, "output_per_m": float("inf")},
        }
        with self.assertLogs("app.pricing", level="WARNING"):
            bill = pricing.calculate_request_billing(
                self.gid, self.aid, "legacy-negative", frozen=frozen,
                cost_config={"mode": "unconfigured"}, prompt_tokens=1000, completion_tokens=100,
            )
        self.assertEqual(bill["sale_cost_od"], 0.0)
        self.assertEqual(bill["sale_rates"]["input_per_m"], 0.0)
        self.assertEqual(bill["price_snapshot"]["factor"], 1.0)
        self.assertTrue(all(v >= 0 and math.isfinite(v) for v in bill["sale_rates"].values()))

    def test_zero_sale_positive_cost_is_not_turned_into_negative_charge(self):
        gateway_db.upsert_model_price_override("free-model", {"input_per_m": 0, "output_per_m": 0})
        cfg = {"mode": "balance", "units": 100, "amount": 30}
        bill = pricing.calculate_request_billing(
            self.gid, self.aid, "free-model", prompt_tokens=1000, completion_tokens=100,
            upstream_credits=50, cost_config=cfg,
        )
        self.assertEqual(bill["sale_cost_od"], 0.0)
        self.assertAlmostEqual(bill["upstream_cost_od"], 15.0, places=8)
        self.assertAlmostEqual(bill["profit_od"], -15.0, places=8)
        self.assertTrue(bill["price_snapshot"]["meter"]["known"])
        # Recording keeps actual upstream cost but never credits/converts a negative sale.
        gateway_db.record_usage(
            key_id=None, user_id=self.uid, group_id=self.gid, account_id=self.aid,
            protocol="openai", model="free-model", prompt_tokens=1000, completion_tokens=100,
            cost_od=bill["sale_cost_od"], upstream_cost_od=bill["upstream_cost_od"],
            profit_od=bill["profit_od"],
        )
        row = gateway_db.list_usage_logs(user_id=self.uid, is_superadmin=True)[0]
        self.assertEqual(row["cost_od"], 0.0)
        self.assertAlmostEqual(row["upstream_cost_od"], 15.0, places=8)

    def test_tiny_price_cache_tokens_and_type_confusion(self):
        rates = {"input_per_m": 0.000001, "output_per_m": 0.000001,
                 "cache_read_per_m": 0.0000001, "cache_write_per_m": 0.0000002}
        cost = pricing._calc_tokens_od(
            rates, prompt_tokens=1_000_000, completion_tokens=1_000_000,
            cache_read_tokens=500_000, cache_write_tokens=100_000,
        )
        self.assertEqual(cost, Decimal("0.00000147"))
        # Invalid types/negative values are neutralized rather than becoming free multipliers or negatives.
        dirty = {"input_per_m": True, "output_per_m": "not-a-number",
                 "cache_read_per_m": None, "cache_write_per_m": -100}
        self.assertEqual(pricing._calc_tokens_od(dirty, prompt_tokens=1_000_000), Decimal("0"))
        negative_write = {"input_per_m": 1, "output_per_m": 0, "cache_write_per_m": -100}
        self.assertGreaterEqual(pricing._calc_tokens_od(
            negative_write, prompt_tokens=1_000_000, cache_write_tokens=1_000_000
        ), Decimal(0))
        # Missing cache read falls back to input price; explicit zero remains zero.
        self.assertEqual(pricing._calc_tokens_od(
            {"input_per_m": 1, "output_per_m": 0}, prompt_tokens=1_000_000,
            cache_read_tokens=1_000_000,
        ), Decimal("1.00000000"))
        self.assertEqual(pricing._calc_tokens_od(
            {"input_per_m": 1, "output_per_m": 0, "cache_read_per_m": 0},
            prompt_tokens=1_000_000, cache_read_tokens=1_000_000,
        ), Decimal("0"))

    def test_huge_usage_and_price_overflow_and_precision(self):
        huge = {"input_per_m": 1e300, "output_per_m": "1e300",
                "cache_read_per_m": float("inf"), "cache_write_per_m": -1e300}
        cost = pricing._calc_tokens_od(
            huge, prompt_tokens=10**100, completion_tokens=10**100,
            cache_read_tokens=10**100, cache_write_tokens=10**100,
        )
        self.assertTrue(cost.is_finite())
        self.assertGreater(cost, Decimal(0))
        self.assertLessEqual(cost, Decimal("1000000000000000"))
        # Huge legacy model row and factor are clamped; product remains finite.
        with db.db() as conn:
            conn.execute(
                """INSERT INTO model_prices(
                    model_id, provider, input_per_m, output_per_m, cache_read_per_m,
                    cache_write_per_m, context_window, max_output, source, is_override, updated_at
                ) VALUES('huge-model','x',1e300,1e300,1e300,1e300,0,0,'manual',1,'2026-01-01 00:00:00')"""
            )
        with self.assertLogs("app.pricing", level="WARNING"):
            quote = pricing.tariff("huge-model", 1e300)
        self.assertEqual(quote["factor"], 1000.0)
        self.assertTrue(all(math.isfinite(v) and v >= 0 for v in quote["sale"].values()))
        bill = pricing.calculate_request_billing(
            self.gid, self.aid, "huge-model", frozen=quote,
            cost_config={"mode": "balance", "amount": 1e9, "units": 1e-6},
            prompt_tokens=10**100, completion_tokens=10**100, upstream_credits=1e300,
        )
        self.assertTrue(math.isfinite(bill["sale_cost_od"]))
        self.assertTrue(math.isfinite(bill["upstream_cost_od"]))
        self.assertTrue(math.isfinite(bill["profit_od"]))

    def test_image_billing_uses_sanitized_factor(self):
        self.assertEqual(pricing.tariff("img", 0.5, image=True)["unit_price_od"], 0.025)
        self.assertEqual(pricing.tariff("img", 2, image=True)["unit_price_od"], 0.1)
        self.assertEqual(pricing.tariff("img", 0, image=True)["unit_price_od"], 0)
        with self.assertLogs("app.gateway_db", level="WARNING"):
            quote = pricing.tariff("img", -3, image=True)
        self.assertEqual(quote["factor"], 1.0)
        self.assertEqual(quote["unit_price_od"], 0.05)
        self.assertTrue(quote.get("warnings"))

    def test_legacy_account_billing_config_is_sanitized_and_observable(self):
        with db.db() as conn:
            conn.execute(
                """INSERT INTO account_billing_configs(account_id, mode, config_json, updated_at)
                   VALUES(?, 'balance', ?, '2026-01-01 00:00:00')""",
                (self.aid, json.dumps({"mode": "balance", "amount": -50, "units": 100})),
            )
        with self.assertLogs("app.platform_db", level="WARNING"):
            cfg = platform_db.get_account_billing(self.aid)
        self.assertEqual(cfg["amount"], 0.0)
        bill = pricing.calculate_request_billing(
            self.gid, self.aid, "deepseek-r1", prompt_tokens=1000, completion_tokens=100,
            upstream_credits=20,
        )
        self.assertEqual(bill["upstream_cost_od"], 0.0)
        self.assertGreaterEqual(bill["profit_od"], 0.0)
        with db.db() as conn:
            conn.execute(
                "UPDATE account_billing_configs SET config_json=? WHERE account_id=?",
                (json.dumps({"mode": "balance", "amount": 10, "units": 0}), self.aid),
            )
        with self.assertLogs("app.platform_db", level="WARNING"):
            cfg = platform_db.get_account_billing(self.aid)
        self.assertEqual(cfg["mode"], "unconfigured")

    def test_legacy_gateway_settings_are_sanitized_without_losing_other_fields(self):
        raw = {"gateway": {"api_prefix": "/legacy/v1", "fallback_input_per_m": -5,
                           "fallback_output_per_m": 3.5},
               "chat_prompt": "keep-this-prompt"}
        db._normalize_stored_settings.cache_clear()
        with patch.object(db, "_write_settings", wraps=db._write_settings):
            with db.db() as conn:
                conn.execute("INSERT INTO settings(key,value) VALUES('schedule',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (json.dumps(raw),))
        with self.assertLogs("app.db", level="WARNING"):
            settings = db.load_settings()
        self.assertEqual(settings["chat_prompt"], "keep-this-prompt")
        self.assertEqual(settings["gateway"]["api_prefix"], "/legacy/v1")
        self.assertEqual(settings["gateway"]["fallback_input_per_m"], 1.0)
        self.assertEqual(settings["gateway"]["fallback_output_per_m"], 3.5)
        self.assertEqual(pricing.resolve_model_price("unlisted-review")["input_per_m"], 1.0)
        with patch.object(db, "load_settings", return_value={"gateway": {
            "fallback_input_per_m": float("nan"), "fallback_output_per_m": float("inf")}}):
            with self.assertLogs("app.pricing", level="WARNING"):
                fallback = pricing.resolve_model_price("unlisted-review-2")
        self.assertEqual((fallback["input_per_m"], fallback["output_per_m"]), (1.0, 3.0))
        self.assertTrue(fallback.get("_warnings"))

    def test_sync_price_validation_and_to_per_m_nonfinite(self):
        self.assertEqual(pricing._to_per_m(float("nan")), 0.0)
        self.assertEqual(pricing._to_per_m(float("inf")), 0.0)
        self.assertEqual(pricing._to_per_m(-1), 0.0)
        result = gateway_db.bulk_upsert_official_prices([
            {"model_id": "valid-sync", "input_per_m": 1, "output_per_m": 2},
            {"model_id": "negative-sync", "input_per_m": -1, "output_per_m": 2},
            {"model_id": "nan-sync", "input_per_m": float("nan"), "output_per_m": 2},
        ])
        self.assertEqual(result["synced"], 1)
        self.assertIsNotNone(gateway_db.get_model_price_row("valid-sync"))
        self.assertIsNone(gateway_db.get_model_price_row("negative-sync"))
        self.assertIsNone(gateway_db.get_model_price_row("nan-sync"))

    def test_record_usage_and_reserve_guard_nonfinite_amounts(self):
        for bad in (-1, float("nan"), float("inf"), True):
            with self.subTest(bad=bad):
                with self.assertRaises(gateway_db.SettlementError):
                    gateway_db.reserve_charge("bad-reserve", {
                        "id": 1, "user_id": self.uid, "group_id": self.gid,
                    }, bad, None)
        platform_db.adjust_user_balance(self.uid, 5)
        before = platform_db.get_user_balance(self.uid)
        gateway_db.record_usage(
            key_id=None, user_id=self.uid, group_id=self.gid, account_id=self.aid,
            protocol="openai", model="m", prompt_tokens=1, completion_tokens=1,
            cost_od=float("inf"), upstream_cost_od=float("nan"), profit_od=float("inf"),
            price_snapshot={"x": float("inf"), "nested": {"y": float("nan")}},
        )
        self.assertEqual(platform_db.get_user_balance(self.uid), before)
        row = gateway_db.list_usage_logs(user_id=self.uid, is_superadmin=True)[0]
        self.assertEqual(row["cost_od"], 0.0)
        self.assertEqual(row["upstream_cost_od"], 0.0)
        self.assertEqual(row["profit_od"], 0.0)
        self.assertEqual(row["price_snapshot"]["x"], 0.0)
        self.assertEqual(row["price_snapshot"]["nested"]["y"], 0.0)


class PricePreferenceTests(PricingReviewBase):
    def setUp(self):
        super().setUp()
        self.aid2 = db.create_account("workbuddy_ai", "pricing-account-2", {}, {})
        gateway_db.update_group(self.gid, {"members": [
            {"account_id": self.aid, "priority": 10, "model_routes": {"model": "native-a"}},
            {"account_id": self.aid2, "priority": 1, "model_routes": {"model": "native-b"}},
        ]})

    def test_preference_hit_miss_and_invalid_targets(self):
        samples = {
            (self.aid, "model", "native-a"): dict(ms=100, hit=0.1, success=0.99, n=100),
            (self.aid2, "model", "native-b"): dict(ms=3000, hit=0.99, success=0.9, n=100),
        }
        with patch.object(route_modes, "samples", return_value=samples):
            hit = router.select_candidates(
                self.gid, model="model", scope=("openai", False, "model", False),
                key_prefs={"model": "cache"},
            )
            self.assertEqual(hit[0]["account_id"], self.aid2)
            miss = router.select_candidates(
                self.gid, model="model", scope=("openai", False, "model", False),
                key_prefs={"other": "cache"},
            )
            self.assertEqual(miss[0]["account_id"], self.aid)
            nonexistent = router.select_candidates(
                self.gid, model="model", scope=("openai", False, "model", False),
                key_prefs={"ghost": "speed", "model": "not-a-mode"},
            )
            self.assertEqual(nonexistent[0]["account_id"], self.aid)
            with self.assertRaises(router.GatewayError) as caught:
                router.select_candidates(
                    self.gid, model="ghost", scope=("openai", False, "ghost", False),
                    key_prefs={"ghost": "speed"},
                )
            self.assertEqual(caught.exception.code, "model_not_found")

    def test_disabled_model_preference_does_not_revive_route(self):
        with db.db() as conn:
            conn.execute("UPDATE account_group_members SET enabled=0 WHERE group_id=? AND account_id=?",
                         (self.gid, self.aid2))
        self.assertEqual(
            router.select_candidates(
                self.gid, model="model", scope=("openai", False, "model", False),
                key_prefs={"model": "speed"},
            )[0]["account_id"],
            self.aid,
        )
        preview = route_modes.preview(self.gid, {"ghost": "speed"}, [], with_routes= True)
        self.assertEqual([row["model_id"] for row in preview], ["model"])

    def test_price_mode_orders_official_native_markets_by_sale_price(self):
        members = [
            dict(account_id=1, app="openai", enabled=True, weight=1, priority=10,
                 model_routes={"model": "native-expensive"}),
            dict(account_id=2, app="openai", enabled=True, weight=1, priority=1,
                 model_routes={"model": "native-cheap"}),
        ]
        group = dict(enabled=True, strategy="priority", price_factor=1.0,
                     members=members, allowed_models=["model"])
        markets = {
            "native-expensive": dict(model_id="native-expensive", input_per_m=10, output_per_m=30,
                                     source="manual", is_override=True),
            "native-cheap": dict(model_id="native-cheap", input_per_m=1, output_per_m=3,
                                 source="manual", is_override=True),
        }
        def catalog(member):
            native = member["model_routes"]["model"]
            meta = {"id": "model", "_native": native, "_variants": [
                {"id": "model", "_native": native, "_dot": False}
            ]}
            return "rev", {"model": meta}
        with (
            patch.object(db, "official_keys_enabled", return_value=True),
            patch.object(db, "load_settings", return_value={"gateway": {}}),
            patch.object(gateway_db, "get_group", return_value=group),
            patch.object(router, "health_tracker", router.HealthTracker()),
            patch.object(route_modes, "samples", return_value={}),
            patch.object(pricing, "official_member_catalog", side_effect=catalog),
            patch.object(pricing, "official_catalog_fresh", return_value=True),
            patch.object(pricing, "official_market_price",
                         side_effect=lambda native, public, billing: markets.get(native)),
            patch.object(router, "sharing") if False else patch.object(router, "random"),
        ):
            candidates = router.select_candidates(
                1, model="model", scope=("openai", False, "model", False),
                key_prefs={"model": "price"},
            )
            self.assertEqual(candidates[0]["account_id"], 2)
            self.assertEqual(candidates[0]["upstream_model"], "native-cheap")
            preview = route_modes.preview(1, {"model": "price"}, [], with_routes=True)
            self.assertEqual(preview[0]["routes"]["price"]["sale"]["input_per_m"], 1.0)
            self.assertEqual(preview[0]["routes"]["price"]["sale"]["output_per_m"], 3.0)

    def test_legacy_numeric_price_prefs_normalized_and_api_rejects_unavailable(self):
        self.assertEqual(gateway_db._parse_price_prefs('{"model":42}'), {"model": "balanced"})
        self.assertEqual(gateway_db._parse_price_prefs('{"model":{"account_id":7}}'),
                         {"model": "balanced"})
        self.assertEqual(gateway_db._parse_price_prefs('{"model":-1,"bad":"x"}'), {})
        key, _raw = gateway_db.create_gateway_key(
            self.uid, {"group_id": self.gid, "name": "pref-key"}
        )
        from fastapi.testclient import TestClient
        from app import main
        client = TestClient(main.app)
        headers = {"authorization": "Bearer " + auth.create_session(self.uid)}
        # Warm the explicit routes so the catalog is authoritative.
        ok = client.put(f"/api/my/keys/{key['id']}/price-prefs",
                        headers=headers, json={"model_price_prefs": {"model": "price"}})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["key"]["model_price_prefs"], {"model": "price"})
        ghost = client.put(f"/api/my/keys/{key['id']}/price-prefs",
                           headers=headers, json={"model_price_prefs": {"ghost": "speed"}})
        self.assertEqual(ghost.status_code, 400)
        bad = client.put(f"/api/my/keys/{key['id']}/price-prefs",
                         headers=headers, json={"model_price_prefs": {"model": "bogus"}})
        self.assertEqual(bad.status_code, 400)
        client.close()
        # Stale key preference against a missing model is harmless.
        gateway_db.update_gateway_key(key["id"], {"model_price_prefs": {"ghost": "speed"}}, user_id=self.uid)
        self.assertEqual(
            router.select_candidates(
                self.gid, model="model", scope=("openai", False, "model", False),
                key_prefs={"ghost": "speed"},
            )[0]["account_id"],
            self.aid,
        )


if __name__ == "__main__":
    unittest.main()
