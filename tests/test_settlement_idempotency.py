"""Settlement idempotency, usage caps and interrupted-stream fallbacks."""
from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app import auth, chat, db, gateway_api, gateway_db, gateway_protocols as proto
from app import gateway_router as router, platform_db, sharing, usage


class Base(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=self.scratch, DB_PATH=self.scratch / "panel.db"))
        self.models_cache = {}
        self.enterContext(patch.object(chat, "_models_cache", self.models_cache))
        self.enterContext(patch.object(chat, "_models_generation", {}))
        self.enterContext(patch.object(router, "health_tracker", router.HealthTracker()))
        self.enterContext(patch.object(gateway_api, "_sessions", {}))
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
        self.uid = auth.register_user("settlement-user", "fixture-password-123")["id"]
        platform_db.adjust_user_balance(self.uid, 100.0)
        self.aid = db.create_account("workbuddy_ai", "settlement-account", {}, {})
        self.models_cache[self.aid] = (time.time(), [
            {"id": "deepseek-v4.1-flash", "name": "Fixture", "multiplier": 1.0},
        ])
        self.gid = gateway_db.create_group({
            "name": "settlement-group",
            "members": [{"account_id": self.aid,
                         "model_routes": {"deepseek-flash": "deepseek-v4.1-flash"}}],
            "allowed_models": ["deepseek-flash"],
        })["id"]
        self.key, self.raw = gateway_db.create_gateway_key(
            self.uid, {"group_id": self.gid, "name": "settlement-key"}
        )
        self.info = router.validate_gateway_request(
            self.raw, client_ip="127.0.0.1", model="deepseek-flash"
        )

    def record(self, request_id, *, cost_od=0.25, **overrides):
        return gateway_db.record_usage(
            request_id=request_id,
            key_id=self.key["id"],
            user_id=self.uid,
            group_id=self.gid,
            account_id=self.aid,
            protocol="openai",
            model="deepseek-flash",
            prompt_tokens=10,
            completion_tokens=5,
            cost_od=cost_od,
            **overrides,
        )

    def stream_request(self, *, max_tokens=None, protocol="plain"):
        if protocol == "plain":
            body = {"model": "deepseek-flash", "prompt": "hello", "stream": True}
        else:
            body = {"model": "deepseek-flash", "stream": True,
                    "messages": [{"role": "user", "content": "hello"}]}
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        return (proto.parse_plain_chat(body) if protocol == "plain"
                else proto.parse_openai_chat(body))


class SettlementIdempotencyTests(Base):
    def test_same_request_id_settles_once_and_returns_existing_id(self):
        first = self.record("dup-request", cost_od=0.25)
        second = self.record("dup-request", cost_od=9.0)
        self.assertEqual(first, second)
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["request_id"], "dup-request")
        self.assertAlmostEqual(rows[0]["cost_od"], 0.25, places=8)
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 99.75, places=8)
        self.assertEqual(gateway_db.list_gateway_keys(user_id=self.uid)[0]["used_od"], 0.25)

    def test_different_request_ids_settle_twice(self):
        first = self.record("request-a", cost_od=0.25)
        second = self.record("request-b", cost_od=0.5)
        self.assertNotEqual(first, second)
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["request_id"] for row in rows}, {"request-a", "request-b"})
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 99.25, places=8)

    def test_empty_request_id_keeps_legacy_behavior(self):
        first = self.record(None, cost_od=0.1)
        second = self.record("", cost_od=0.2)
        self.assertNotEqual(first, second)
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 99.7, places=8)

    def test_duplicate_does_not_call_sharing_settle_again(self):
        original = sharing.settle
        calls = []

        def spy(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        with patch.object(sharing, "settle", side_effect=spy):
            first = self.record("settle-once", cost_od=0.25)
            second = self.record("settle-once", cost_od=0.25)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(gateway_db.list_usage_logs(key_id=self.key["id"])), 1)

    def test_concurrent_same_request_id_returns_single_log_and_charge(self):
        original = sharing.settle
        calls = []

        def spy(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        with patch.object(sharing, "settle", side_effect=spy):
            with ThreadPoolExecutor(6) as pool:
                ids = list(pool.map(lambda _: self.record("race-request", cost_od=0.25), range(6)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(calls), 1)
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["request_id"], "race-request")
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 99.75, places=8)


class UsageCapTests(Base):
    def test_count_and_extract_clamp_astronomical_values(self):
        self.assertEqual(usage.MAX_COUNT, 2_000_000)
        self.assertEqual(usage.count(10**30), usage.MAX_COUNT)
        self.assertEqual(usage.count("999999999999999999999"), usage.MAX_COUNT)
        self.assertEqual(usage.count(-1), 0)
        self.assertEqual(usage.count(float("inf")), 0)
        self.assertEqual(usage.count(float("nan")), 0)
        self.assertEqual(usage.count(True), 0)
        self.assertEqual(usage.count(False), 0)
        raw = {
            "prompt_tokens": 10**30,
            "completion_tokens": 10**30,
            "cache_read_input_tokens": 10**30,
            "cache_creation_input_tokens": 10**30,
        }
        extracted = usage.extract(raw)
        self.assertEqual(extracted["prompt_tokens"], usage.MAX_COUNT)
        self.assertEqual(extracted["completion_tokens"], usage.MAX_COUNT)
        self.assertLessEqual(extracted["cache_read_tokens"], extracted["prompt_tokens"])
        self.assertLessEqual(extracted["cache_write_tokens"], extracted["prompt_tokens"])
        derived = usage.extract({
            "input_tokens": 10**30,
            "cache_read_input_tokens": 10**30,
            "cache_creation_input_tokens": 10**30,
        })
        self.assertEqual(derived["prompt_tokens"], usage.MAX_COUNT)
        self.assertLessEqual(derived["cache_read_tokens"], derived["prompt_tokens"])
        self.assertLessEqual(derived["cache_write_tokens"], derived["prompt_tokens"])

    def test_gateway_settlement_clamps_tokens_to_max_tokens_and_absolute_cap(self):
        platform_db.adjust_user_balance(self.uid, 10_000.0)

        async def source(account_id, req):
            yield {"type": "delta", "text": "ok"}
            yield {"type": "usage", "usage": {
                "prompt_tokens": 10**12,
                "completion_tokens": 10**12,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
            }}
            yield {"type": "finish", "reason": "stop"}

        async def run():
            req = proto.parse_openai_chat({
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 8,
            })
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_nonstream(req, self.info, "127.0.0.1")
                self.assertEqual(res.status_code, 200)
            req_stream = proto.parse_openai_chat({
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 8,
                "stream": True,
            })
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                stream = await gateway_api._execute_stream(req_stream, self.info, "127.0.0.1")
                wire = "".join([part async for part in stream.body_iterator])
                self.assertIn("ok", wire)
            req_unbounded = proto.parse_openai_chat({
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": "hi"}],
            })
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_nonstream(req_unbounded, self.info, "127.0.0.1")
                self.assertEqual(res.status_code, 200)

        asyncio.run(run())
        rows = list(reversed(gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)))
        self.assertEqual(len(rows), 3)
        for row in rows[:2]:
            self.assertEqual(row["prompt_tokens"], usage.MAX_COUNT)
            self.assertEqual(row["completion_tokens"], 8)
        self.assertEqual(rows[2]["prompt_tokens"], usage.MAX_COUNT)
        self.assertEqual(rows[2]["completion_tokens"], usage.MAX_COUNT)


class MigrationTests(unittest.TestCase):
    def test_old_database_without_request_id_column_migrates_and_is_usable(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "panel.db"))
        db.init_db()
        platform_db.ensure_tables()
        with db.db() as conn:
            conn.executescript("""
                CREATE TABLE gateway_usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key_id INTEGER,
                    user_id INTEGER,
                    group_id INTEGER,
                    account_id INTEGER,
                    protocol TEXT NOT NULL DEFAULT 'openai',
                    model TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_od REAL NOT NULL DEFAULT 0,
                    upstream_cost_od REAL NOT NULL DEFAULT 0,
                    profit_od REAL NOT NULL DEFAULT 0,
                    pricing_source TEXT NOT NULL DEFAULT 'optimal',
                    billing_mode TEXT NOT NULL DEFAULT 'standard',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    ttft_ms INTEGER NOT NULL DEFAULT 0,
                    status_code INTEGER NOT NULL DEFAULT 200,
                    error TEXT NOT NULL DEFAULT '',
                    client_ip TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    endpoint TEXT,
                    is_stream INTEGER,
                    reasoning_effort TEXT,
                    native_model TEXT,
                    native_app TEXT,
                    price_snapshot TEXT,
                    archive_json TEXT NOT NULL DEFAULT '{}'
                );
                INSERT INTO gateway_usage_logs(protocol, model, prompt_tokens, completion_tokens, created_at)
                VALUES('openai', 'legacy-model', 3, 4, '2026-01-01 00:00:00');
            """)
        gateway_db._tables_ready.discard(str(db.DB_PATH))
        gateway_db.ensure_tables()
        with db.db() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(gateway_usage_logs)")}
            self.assertIn("request_id", columns)
            index = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_gw_logs_request_id'"
            ).fetchone()
            self.assertIsNotNone(index)
            self.assertIn("UNIQUE", index["sql"].upper())
            old = conn.execute("SELECT * FROM gateway_usage_logs ORDER BY id").fetchone()
            self.assertEqual(old["model"], "legacy-model")
            self.assertIsNone(old["request_id"])

        uid = auth.register_user("migration-user", "fixture-password-123")["id"]
        platform_db.adjust_user_balance(uid, 10.0)
        aid = db.create_account("workbuddy_ai", "migration-account", {}, {})
        gid = gateway_db.create_group({
            "name": "migration-group",
            "members": [{"account_id": aid}],
        })["id"]
        key, _ = gateway_db.create_gateway_key(uid, {"group_id": gid, "name": "migration-key"})
        kwargs = dict(
            request_id="after-migration", key_id=key["id"], user_id=uid, group_id=gid,
            account_id=aid, protocol="openai", model="m", prompt_tokens=1,
            completion_tokens=2, cost_od=0.5,
        )
        first = gateway_db.record_usage(**kwargs)
        second = gateway_db.record_usage(**kwargs)
        self.assertEqual(first, second)
        rows = gateway_db.list_usage_logs(key_id=key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["request_id"], "after-migration")
        self.assertAlmostEqual(platform_db.get_user_balance(uid), 9.5, places=8)
        with self.assertRaises(sqlite3.IntegrityError):
            with db.db() as conn:
                conn.execute(
                    "INSERT INTO gateway_usage_logs(request_id, created_at) VALUES(?, ?)",
                    ("after-migration", "2026-01-01 00:00:01"),
                )


class StreamInterruptionTests(Base):
    def test_delta_disconnect_settles_estimated_output_once(self):
        async def source(account_id, req):
            yield {"type": "delta", "text": "partial answer"}

        async def run():
            req = self.stream_request(max_tokens=128)
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_stream(req, self.info, "127.0.0.1")
                iterator = res.body_iterator
                first = await anext(iterator)
                self.assertIn("partial answer", first)
                await iterator.aclose()

        asyncio.run(run())
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status_code"], 499)
        self.assertGreater(row["cost_od"], 0)
        self.assertGreater(row["completion_tokens"], 0)
        self.assertTrue(row["request_id"])
        balance = platform_db.get_user_balance(self.uid)
        self.assertAlmostEqual(balance, 100.0 - row["cost_od"], places=8)
        # Repeating settlement for the same request is a no-op.
        again = self.record(row["request_id"], cost_od=row["cost_od"] * 10)
        self.assertEqual(again, row["id"])
        self.assertEqual(len(gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)), 1)
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), balance, places=8)
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gateway_charge_holds").fetchone()[0], 0)

    def test_no_output_disconnect_does_not_charge(self):
        async def source(account_id, req):
            yield {"type": "keepalive"}
            await asyncio.Event().wait()

        async def run():
            req = self.stream_request()
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_stream(req, self.info, "127.0.0.1")
                iterator = res.body_iterator
                first = await anext(iterator)
                self.assertIn("keep-alive", first)
                await iterator.aclose()

        asyncio.run(run())
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status_code"], 499)
        self.assertEqual(rows[0]["cost_od"], 0)
        self.assertEqual(rows[0]["completion_tokens"], 0)
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 100.0, places=8)
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gateway_charge_holds").fetchone()[0], 0)

    def test_upstream_error_after_output_settles_once(self):
        async def source(account_id, req):
            yield {"type": "delta", "text": "partial before upstream failure"}
            raise router.GatewayError("upstream failed", status_code=502, code="upstream_retryable")

        async def run():
            req = self.stream_request(max_tokens=128)
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_stream(req, self.info, "127.0.0.1")
                return "".join([part async for part in res.body_iterator])

        wire = asyncio.run(run())
        self.assertIn("partial before upstream failure", wire)
        self.assertIn("error", wire)
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status_code"], 502)
        self.assertGreater(row["cost_od"], 0)
        self.assertGreater(row["completion_tokens"], 0)
        self.assertTrue(row["request_id"])
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid),
                               100.0 - row["cost_od"], places=8)
        with db.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gateway_charge_holds").fetchone()[0], 0)

    def test_reasoning_only_upstream_error_is_not_billed(self):
        async def source(account_id, req):
            yield {"type": "reasoning", "text": "reasoning only"}
            raise router.GatewayError("upstream failed", status_code=502, code="upstream_retryable")

        async def run():
            req = self.stream_request(max_tokens=128)
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_stream(req, self.info, "127.0.0.1")
                return "".join([part async for part in res.body_iterator])

        wire = asyncio.run(run())
        self.assertIn("reasoning_delta", wire)
        rows = gateway_db.list_usage_logs(key_id=self.key["id"], is_superadmin=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status_code"], 502)
        self.assertEqual(rows[0]["cost_od"], 0)
        self.assertEqual(rows[0]["completion_tokens"], 0)
        self.assertAlmostEqual(platform_db.get_user_balance(self.uid), 100.0, places=8)


if __name__ == "__main__":
    unittest.main()
