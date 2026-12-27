"""Tests for GET /api/gateway/health-summary and its SQL aggregation helpers."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, chat, db, gateway_db, gateway_router as router, main, platform_db


class HealthSummaryBase(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            db, DATA_DIR=self.scratch, DB_PATH=self.scratch / "panel.db",
        ))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.object(chat, "_models_generation", {}))
        self.enterContext(patch.object(router, "health_tracker", router.HealthTracker()))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({
            "auth": {"registration_enabled": True, "require_email_verification": False},
            "gateway": {
                "max_failover_attempts": 3, "request_timeout_sec": 120,
                "circuit_breaker_threshold": 3, "circuit_breaker_cooldown_sec": 60,
            },
        })
        self.admin = auth.register_user("health-admin", "fixture-password-123")
        self.viewer = auth.register_user("health-viewer", "fixture-password-123")
        self.admin_client = TestClient(
            main.app, headers={"authorization": "Bearer " + auth.create_session(self.admin["id"])},
        )
        self.viewer_client = TestClient(
            main.app, headers={"authorization": "Bearer " + auth.create_session(self.viewer["id"])},
        )
        self.anon_client = TestClient(main.app)
        self.addCleanup(self.admin_client.close)
        self.addCleanup(self.viewer_client.close)
        self.addCleanup(self.anon_client.close)

    def insert_log(
        self,
        created_at: str,
        *,
        status_code: int = 200,
        latency_ms: int = 0,
        ttft_ms: int = 0,
        model: str = "model-a",
        account_id: int | None = 1,
        group_id: int | None = 1,
        key_id: int | None = 1,
        user_id: int | None = 1,
        error: str = "",
        client_ip: str = "198.51.100.7",
    ) -> int:
        with db.db() as conn:
            cur = conn.execute(
                """
                INSERT INTO gateway_usage_logs(
                    key_id, user_id, group_id, account_id, protocol, model,
                    latency_ms, ttft_ms, status_code, error, client_ip, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    key_id, user_id, group_id, account_id, "openai", model,
                    latency_ms, ttft_ms, status_code, error, client_ip, created_at,
                ),
            )
            return int(cur.lastrowid)

    def get_summary(self, *, now: datetime, client=None):
        with patch.object(db, "now_cn", return_value=now):
            return (client or self.admin_client).get("/api/gateway/health-summary")


class HealthSummaryTests(HealthSummaryBase):
    def test_window_boundaries_use_beijing_time_range(self):
        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        exact = now.strftime("%Y-%m-%d %H:%M:%S")
        self.insert_log(exact)  # included in both windows
        self.insert_log((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))  # included in both
        self.insert_log((now - timedelta(hours=1, seconds=1)).strftime("%Y-%m-%d %H:%M:%S"))  # 24h only
        self.insert_log((now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"))  # 24h only (inclusive)
        self.insert_log((now - timedelta(hours=24, seconds=1)).strftime("%Y-%m-%d %H:%M:%S"))  # excluded
        self.insert_log((now + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"))  # future excluded

        response = self.get_summary(now=now)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["generated_at"], exact)
        self.assertEqual(set(body["windows"]), {"1h", "24h"})
        self.assertEqual(body["windows"]["1h"]["total"], 2)
        self.assertEqual(body["windows"]["24h"]["total"], 4)

    def test_success_percentiles_error_categories_and_no_sensitive_fields(self):
        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        ts = (now - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            (200, 100, 20, "model-a", 1),
            (204, 200, 40, "model-a", 1),
            (299, 300, 0, "model-b", 2),
            (400, 400, 60, "model-a", 1),
            (404, 0, 80, "model-b", 2),
            (429, 500, 100, "model-a", 1),
            (499, 600, 120, "model-c", 3),
            (500, 700, 0, "model-a", 1),
            (503, 800, 140, "model-d", 4),
            (302, 900, 160, "model-a", 1),
        ]
        for index, (status, latency, ttft, model, account_id) in enumerate(rows):
            self.insert_log(
                ts, status_code=status, latency_ms=latency, ttft_ms=ttft,
                model=model, account_id=account_id, key_id=100 + index,
                user_id=200 + index, error=f"SECRET_UPSTREAM_ERROR_{index}",
                client_ip=f"203.0.113.{index + 1}",
            )

        body = self.get_summary(now=now).json()
        for key in ("1h", "24h"):
            window = body["windows"][key]
            self.assertEqual(window["total"], 10)
            self.assertEqual(window["success"], 3)
            self.assertEqual(window["failed"], 7)
            self.assertAlmostEqual(window["success_rate"], 0.3)
            self.assertEqual(window["latency_ms"], {"p50": 500, "p95": 900, "samples": 9})
            self.assertEqual(window["ttft_ms"], {"p50": 80, "p95": 160, "samples": 8})
            errors = window["errors"]
            self.assertEqual(errors, {
                "total": 7,
                "client_4xx": 2,
                "rate_limited_429": 1,
                "upstream_5xx": 2,
                "interrupted_499": 1,
                "other": 1,
            })
            self.assertEqual(
                sum(errors[name] for name in gateway_db.HEALTH_ERROR_KEYS),
                window["failed"],
            )
            self.assertEqual(
                sum(errors[name] for name in gateway_db.HEALTH_ERROR_KEYS),
                errors["total"],
            )
            self.assertEqual(window["top_error_models"][0], {"model": "model-a", "count": 4})
            self.assertEqual(window["top_error_accounts"][0], {"account_id": 1, "count": 4})
            self.assertLessEqual(len(window["top_error_models"]), gateway_db.HEALTH_TOP_ERROR_LIMIT)
            self.assertLessEqual(len(window["top_error_accounts"]), gateway_db.HEALTH_TOP_ERROR_LIMIT)

        raw = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("SECRET_UPSTREAM_ERROR", raw)
        self.assertNotIn("203.0.113.", raw)
        self.assertNotIn("client_ip", raw)

        def walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    self.assertNotIn(key, {"error", "client_ip", "key_id", "user_id"})
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)

        walk(body)

    def test_empty_windows_return_null_rates_and_percentiles(self):
        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        response = self.get_summary(now=now)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        for key in ("1h", "24h"):
            window = body["windows"][key]
            self.assertEqual(window["total"], 0)
            self.assertEqual(window["success"], 0)
            self.assertEqual(window["failed"], 0)
            self.assertIsNone(window["success_rate"])
            self.assertEqual(window["latency_ms"], {"p50": None, "p95": None, "samples": 0})
            self.assertEqual(window["ttft_ms"], {"p50": None, "p95": None, "samples": 0})
            self.assertEqual(window["errors"], {
                "total": 0,
                "client_4xx": 0,
                "rate_limited_429": 0,
                "upstream_5xx": 0,
                "interrupted_499": 0,
                "other": 0,
            })
            self.assertEqual(window["top_error_models"], [])
            self.assertEqual(window["top_error_accounts"], [])
        self.assertEqual(body["health"]["accounts"], 0)
        self.assertEqual(body["health"]["circuit_open"], 0)

    def test_permissions_match_gateway_logs(self):
        self.assertEqual(self.anon_client.get("/api/gateway/health-summary").status_code, 401)
        self.assertEqual(self.viewer_client.get("/api/gateway/health-summary").status_code, 403)
        self.assertEqual(self.admin_client.get("/api/gateway/health-summary").status_code, 200)
        # The existing admin endpoint keeps the same permission boundary.
        self.assertEqual(self.viewer_client.get("/api/gateway/logs").status_code, 403)
        self.assertEqual(self.anon_client.get("/api/gateway/logs").status_code, 401)

    def test_circuit_summary_reuses_health_tracker_snapshot(self):
        tracker = router.health_tracker
        scope = ("openai", False, "model", False)
        tracker.outcome(1, scope, ok=False, threshold=1, cooldown=60)  # circuit open
        tracker.deny_channel(2, scope)  # denied
        for _ in range(3):
            tracker.outcome(3, scope, ok=False, threshold=10)  # consecutive >= 3, not open
        tracker.outcome(4, scope, ok=True, latency=120, first=40)  # clean
        for _ in range(3):
            tracker.outcome(5, scope, ok=False, threshold=3, cooldown=60)  # open + consecutive >= 3

        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=db.TZ)
        body = self.get_summary(now=now).json()
        health = body["health"]
        self.assertEqual(health["accounts"], 5)
        self.assertEqual(health["circuit_open"], 2)
        self.assertEqual(health["denied"], 1)
        self.assertEqual(health["consecutive_errors_ge_3"], 2)
        self.assertEqual(health["account_ids"], {
            "circuit_open": [1, 5],
            "denied": [2],
            "consecutive_errors_ge_3": [3, 5],
        })
        self.assertEqual(health["account_id_limit"], 20)

    def test_health_summary_account_id_lists_are_bounded_but_counts_are_full(self):
        tracker = router.health_tracker
        scope = ("openai", False, "model", False)
        for aid in (3, 1, 2):
            tracker.outcome(aid, scope, ok=False, threshold=1, cooldown=60)
        snapshot = dict(tracker.snapshot())
        summary = router.summarize_health(snapshot, account_id_limit=2)
        self.assertEqual(summary["circuit_open"], 3)
        self.assertEqual(summary["account_ids"]["circuit_open"], [1, 2])
        self.assertEqual(summary["account_id_limit"], 2)


if __name__ == "__main__":
    unittest.main()
