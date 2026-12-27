"""Billing consistency abnormal-path tests: holds, failover, refunds and ledger."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app import (
    auth,
    chat,
    db,
    gateway_api,
    gateway_db,
    gateway_protocols as proto,
    gateway_router as router,
    platform_db,
    scheduler,
    sharing,
)
from app.hosting import ledger as hosting_ledger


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
        self.uid = auth.register_user("consistency-user", "fixture-password-123")["id"]
        platform_db.adjust_user_balance(self.uid, 100.0)
        self.aid = db.create_account("workbuddy_ai", "consistency-account", {}, {})
        self.models_cache[self.aid] = (time.time(), [
            {"id": "deepseek-v4.1-flash", "name": "Fixture", "multiplier": 1.0},
        ])
        self.gid = gateway_db.create_group({
            "name": "consistency-group",
            "members": [{"account_id": self.aid,
                         "model_routes": {"deepseek-flash": "deepseek-v4.1-flash"}}],
            "allowed_models": ["deepseek-flash"],
        })["id"]
        self.key, self.raw = gateway_db.create_gateway_key(
            self.uid, {"group_id": self.gid, "name": "consistency-key"}
        )
        self.info = router.validate_gateway_request(
            self.raw, client_ip="127.0.0.1", model="deepseek-flash"
        )

    def _add_account(self, name):
        aid = db.create_account("workbuddy_ai", name, {}, {})
        self.models_cache[aid] = (time.time(), [
            {"id": "deepseek-v4.1-flash", "name": "Fixture", "multiplier": 1.0},
        ])
        return aid

    @staticmethod
    def _candidates(*aids):
        return [
            {
                "account_id": aid,
                "app": "workbuddy_ai",
                "upstream_model": "deepseek-v4.1-flash",
                "enabled": True,
            }
            for aid in aids
        ]

    def _record(self, request_id, *, cost_od=0.25, **overrides):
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

    @staticmethod
    def _request(stream=False):
        return proto.parse_openai_chat({
            "model": "deepseek-flash",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": stream,
        })

    def _holds(self):
        with db.db() as conn:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in (
                    "gateway_charge_holds",
                    "hosting_budget_holds",
                    "hosting_requests",
                )
            }

    def _balance(self):
        return platform_db.get_user_balance(self.uid)

    def _usage_rows(self):
        return list(reversed(gateway_db.list_usage_logs(
            key_id=self.key["id"], is_superadmin=True
        )))


class DuplicateSettlementTests(Base):
    def test_duplicate_settlement_after_new_reservation_cleans_hold(self):
        gateway_db.reserve_charge("dup-retry", self.key, 0.5, self.aid)
        first = self._record("dup-retry", cost_od=0.25)
        self.assertAlmostEqual(self._balance(), 99.75, places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)

        # A retried worker may reserve again before discovering the settled row.
        gateway_db.reserve_charge("dup-retry", self.key, 0.5, self.aid)
        self.assertEqual(self._holds()["gateway_charge_holds"], 1)
        second = self._record("dup-retry", cost_od=9.0)
        self.assertEqual(first, second)
        self.assertEqual(len(self._usage_rows()), 1)
        self.assertAlmostEqual(self._balance(), 99.75, places=8)
        self.assertAlmostEqual(self._usage_rows()[0]["cost_od"], 0.25, places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)
        self.assertEqual(self._holds()["hosting_budget_holds"], 0)
        self.assertEqual(self._holds()["hosting_requests"], 0)

    def test_concurrent_duplicate_settlement_charges_once(self):
        gateway_db.reserve_charge("race-dup", self.key, 0.5, self.aid)
        with ThreadPoolExecutor(6) as pool:
            ids = list(pool.map(lambda _: self._record("race-dup", cost_od=0.25), range(6)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self._usage_rows()), 1)
        self.assertAlmostEqual(self._balance(), 99.75, places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)

    def test_stream_interruption_retry_settlement_does_not_charge_twice(self):
        async def source(account_id, req):
            yield {"type": "delta", "text": "partial answer"}

        async def interrupted():
            req = self._request(stream=True)
            with patch.object(gateway_api, "_stream_ide_bridge", source):
                res = await gateway_api._execute_stream(req, self.info, "127.0.0.1")
                iterator = res.body_iterator
                while True:
                    chunk = await anext(iterator)
                    if "partial answer" in chunk:
                        break
                await iterator.aclose()

        asyncio.run(interrupted())
        rows = self._usage_rows()
        self.assertEqual(len(rows), 1)
        first = rows[0]
        self.assertEqual(first["status_code"], 499)
        self.assertGreater(first["cost_od"], 0)
        balance = self._balance()
        self.assertAlmostEqual(balance, 100.0 - first["cost_od"], places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)

        # Retry final settlement with the same request_id and a larger estimate.
        req = self._request(stream=True)
        with patch.object(gateway_api, "_stream_ide_bridge", source):
            bill = gateway_api._settle_stream(
                self.info, self.aid, req, req, {
                    "id": self.aid, "app": "workbuddy_ai",
                    "credential": {}, "profile": {},
                }, 1.0, {"prompt_tokens": 10, "completion_tokens": 100},
                None, "larger retry output", [], "stop",
                request_id=first["request_id"], latency_ms=10, ttft_ms=5,
                estimate_output="larger retry output",
            )
        self.assertEqual(bill["sale_cost_od"] > 0, True)
        rows = self._usage_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], first["id"])
        self.assertEqual(rows[0]["status_code"], 499)
        self.assertAlmostEqual(rows[0]["cost_od"], first["cost_od"], places=8)
        self.assertAlmostEqual(self._balance(), balance, places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)


class FailoverBillingTests(Base):
    def test_terminal_4xx_failover_success_charges_once(self):
        second = self._add_account("failover-terminal")
        seen = []

        async def source(account_id, req):
            seen.append(account_id)
            if account_id == self.aid:
                raise router.GatewayError("auth failed", status_code=401, code="upstream_auth")
            yield {"type": "delta", "text": "ok from second"}
            yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            yield {"type": "finish", "reason": "stop"}

        with (
            patch.object(
                gateway_api, "_candidates",
                AsyncMock(return_value=self._candidates(self.aid, second)),
            ),
            patch.object(gateway_api, "_stream_ide_bridge", source),
        ):
            res = asyncio.run(gateway_api._execute_nonstream(
                self._request(), self.info, "127.0.0.1"
            ))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(seen, [self.aid, second])
        rows = self._usage_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status_code"], 200)
        self.assertEqual(rows[0]["account_id"], second)
        self.assertGreater(rows[0]["cost_od"], 0)
        self.assertAlmostEqual(self._balance(), 100.0 - rows[0]["cost_od"], places=8)
        self.assertEqual(self._holds(), {
            "gateway_charge_holds": 0,
            "hosting_budget_holds": 0,
            "hosting_requests": 0,
        })

    def test_5xx_failover_success_charges_once(self):
        second = self._add_account("failover-5xx")
        seen = []

        async def source(account_id, req):
            seen.append(account_id)
            if account_id == self.aid:
                raise router.GatewayError("upstream busy", status_code=503, code="upstream_unavailable")
            yield {"type": "delta", "text": "recovered"}
            yield {"type": "usage", "usage": {"prompt_tokens": 8, "completion_tokens": 4}}
            yield {"type": "finish", "reason": "stop"}

        with (
            patch.object(
                gateway_api, "_candidates",
                AsyncMock(return_value=self._candidates(self.aid, second)),
            ),
            patch.object(gateway_api, "_stream_ide_bridge", source),
        ):
            res = asyncio.run(gateway_api._execute_nonstream(
                self._request(), self.info, "127.0.0.1"
            ))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(seen, [self.aid, second])
        rows = self._usage_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status_code"], 200)
        self.assertGreater(rows[0]["cost_od"], 0)
        self.assertAlmostEqual(self._balance(), 100.0 - rows[0]["cost_od"], places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)

    def test_timeout_failover_success_charges_once(self):
        second = self._add_account("failover-timeout")
        seen = []

        async def source(account_id, req):
            seen.append(account_id)
            if account_id == self.aid:
                raise httpx.ReadTimeout("upstream read timeout")
            yield {"type": "delta", "text": "after timeout"}
            yield {"type": "usage", "usage": {"prompt_tokens": 6, "completion_tokens": 3}}
            yield {"type": "finish", "reason": "stop"}

        with (
            patch.object(
                gateway_api, "_candidates",
                AsyncMock(return_value=self._candidates(self.aid, second)),
            ),
            patch.object(gateway_api, "_stream_ide_bridge", source),
        ):
            res = asyncio.run(gateway_api._execute_nonstream(
                self._request(), self.info, "127.0.0.1"
            ))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(seen, [self.aid, second])
        rows = self._usage_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status_code"], 200)
        self.assertGreater(rows[0]["cost_od"], 0)
        self.assertAlmostEqual(self._balance(), 100.0 - rows[0]["cost_od"], places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)

    def test_all_accounts_fail_does_not_charge_and_releases_holds(self):
        second = self._add_account("all-fail")
        seen = []

        async def source(account_id, req):
            seen.append(account_id)
            raise router.GatewayError("upstream failed", status_code=502, code="upstream_error")
            yield

        with (
            patch.object(
                gateway_api, "_candidates",
                AsyncMock(return_value=self._candidates(self.aid, second)),
            ),
            patch.object(gateway_api, "_stream_ide_bridge", source),
        ):
            res = asyncio.run(gateway_api._execute_nonstream(
                self._request(), self.info, "127.0.0.1"
            ))
        self.assertEqual(res.status_code, 502)
        self.assertEqual(seen, [self.aid, second])
        self.assertAlmostEqual(self._balance(), 100.0, places=8)
        rows = self._usage_rows()
        self.assertTrue(all(row["cost_od"] == 0 for row in rows))
        self.assertEqual(self._holds(), {
            "gateway_charge_holds": 0,
            "hosting_budget_holds": 0,
            "hosting_requests": 0,
        })
        with db.db() as conn:
            key = conn.execute(
                "SELECT used_od FROM gateway_keys WHERE id=?", (self.key["id"],)
            ).fetchone()
            self.assertEqual(key[0], 0)

    def test_stream_failover_success_charges_once(self):
        second = self._add_account("stream-failover")
        seen = []

        async def source(account_id, req):
            seen.append(account_id)
            if account_id == self.aid:
                raise router.GatewayError("upstream busy", status_code=503, code="upstream_unavailable")
            yield {"type": "delta", "text": "stream ok"}
            yield {"type": "usage", "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
            yield {"type": "finish", "reason": "stop"}

        async def run():
            with (
                patch.object(
                    gateway_api, "_candidates",
                    AsyncMock(return_value=self._candidates(self.aid, second)),
                ),
                patch.object(gateway_api, "_stream_ide_bridge", source),
            ):
                res = await gateway_api._execute_stream(
                    self._request(stream=True), self.info, "127.0.0.1"
                )
                return "".join([part async for part in res.body_iterator])

        wire = asyncio.run(run())
        self.assertIn("stream ok", wire)
        self.assertEqual(seen, [self.aid, second])
        rows = self._usage_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status_code"], 200)
        self.assertGreater(rows[0]["cost_od"], 0)
        self.assertAlmostEqual(self._balance(), 100.0 - rows[0]["cost_od"], places=8)
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)


class HoldFailureTests(Base):
    def test_settlement_exception_releases_reserved_hold_and_rolls_back(self):
        async def source(account_id, req):
            yield {"type": "delta", "text": "ok"}
            yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            yield {"type": "finish", "reason": "stop"}

        with (
            patch.object(gateway_api, "_stream_ide_bridge", source),
            patch.object(sharing, "settle", side_effect=RuntimeError("settlement boom")),
        ):
            with self.assertRaises(RuntimeError):
                asyncio.run(gateway_api._execute_nonstream(
                    self._request(), self.info, "127.0.0.1"
                ))
        self.assertAlmostEqual(self._balance(), 100.0, places=8)
        self.assertEqual(self._usage_rows(), [])
        self.assertEqual(self._holds(), {
            "gateway_charge_holds": 0,
            "hosting_budget_holds": 0,
            "hosting_requests": 0,
        })

    def test_expired_hold_stops_blocking_and_is_reclaimed_on_next_reservation(self):
        with db.db() as conn:
            conn.execute(
                "UPDATE gateway_keys SET quota_limit_od=100 WHERE id=?",
                (self.key["id"],),
            )
        gateway_db.reserve_charge("expired-hold", self.key, 80.0, self.aid)
        with self.assertRaises(gateway_db.SettlementError):
            gateway_db.reserve_charge("blocked-hold", self.key, 30.0, self.aid)
        with db.db() as conn:
            conn.execute(
                "UPDATE gateway_charge_holds SET expires_at=? WHERE request_id=?",
                (int(time.time()) - 10, "expired-hold"),
            )
        gateway_db.reserve_charge("fresh-hold", self.key, 50.0, self.aid)
        with db.db() as conn:
            request_ids = {
                row[0] for row in conn.execute(
                    "SELECT request_id FROM gateway_charge_holds"
                ).fetchall()
            }
        self.assertEqual(request_ids, {"fresh-hold"})
        gateway_db.release_charge("fresh-hold")
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)

    def test_streaming_settlement_exception_releases_hold(self):
        async def source(account_id, req):
            yield {"type": "delta", "text": "partial"}
            yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            yield {"type": "finish", "reason": "stop"}

        async def run():
            with (
                patch.object(gateway_api, "_stream_ide_bridge", source),
                patch.object(sharing, "settle", side_effect=RuntimeError("stream settle boom")),
            ):
                res = await gateway_api._execute_stream(
                    self._request(stream=True), self.info, "127.0.0.1"
                )
                with self.assertRaises(RuntimeError):
                    async for _ in res.body_iterator:
                        pass

        asyncio.run(run())
        self.assertAlmostEqual(self._balance(), 100.0, places=8)
        self.assertEqual(self._usage_rows(), [])
        self.assertEqual(self._holds()["gateway_charge_holds"], 0)


class RefundAndLedgerIdempotencyTests(Base):
    def _earn(self, log_id, *, income=9.5, charge=10.0, fee=0.5,
              fee_rate=5, state="available", available_at="2026-01-03 00:00:00",
              now="2026-01-01 00:00:00"):
        with db.db() as conn:
            return hosting_ledger.record_earn(
                conn,
                aid=self.aid,
                owner=self.uid,
                usage_log_id=log_id,
                charge_od=charge,
                fee_rate=fee_rate,
                fee_od=fee,
                income_od=income,
                state=state,
                available_at=available_at,
                now=now,
            )

    def _refund(self, ledger_id, reason="audit test"):
        with db.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return hosting_ledger.refund_earn(
                conn, ledger_id, actor={"id": self.uid, "username": "admin"},
                reason=reason,
            )

    def test_repeated_refund_is_idempotent_for_available_and_pending(self):
        available_id = self._earn(9001, income=9.5)
        before = self._balance()
        first = self._refund(available_id)
        self.assertFalse(first["already_refunded"])
        self.assertAlmostEqual(self._balance(), before - 9.5, places=8)
        second = self._refund(available_id)
        self.assertTrue(second["already_refunded"])
        self.assertEqual(second["refund_id"], first["refund_id"])
        self.assertAlmostEqual(self._balance(), before - 9.5, places=8)

        pending_id = self._earn(
            9002, state="pending", available_at="2026-01-03 00:00:00"
        )
        pending_first = self._refund(pending_id)
        pending_second = self._refund(pending_id)
        self.assertTrue(pending_second["already_refunded"])
        self.assertEqual(pending_second["refund_id"], pending_first["refund_id"])
        self.assertAlmostEqual(self._balance(), before - 9.5, places=8)
        with db.db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM hosting_ledger WHERE usage_log_id=9001").fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM hosting_ledger WHERE usage_log_id=9002").fetchone()[0],
                2,
            )
            states = conn.execute(
                "SELECT kind, state FROM hosting_ledger WHERE usage_log_id=9002 ORDER BY id"
            ).fetchall()
            self.assertEqual([tuple(row) for row in states], [
                ("earn", "voided"), ("refund", "voided"),
            ])

    def test_concurrent_refund_deducts_once(self):
        ledger_id = self._earn(9003, income=2.0, charge=2.0, fee=0.0, fee_rate=0)
        before = self._balance()

        def worker():
            with db.db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                result = hosting_ledger.refund_earn(
                    conn, ledger_id, actor={"id": self.uid, "username": "admin"},
                    reason="parallel refund",
                )
                return result["already_refunded"]

        with ThreadPoolExecutor(2) as pool:
            results = sorted(pool.map(lambda _: worker(), range(2)))
        self.assertEqual(results, [False, True])
        self.assertAlmostEqual(self._balance(), before - 2.0, places=8)
        with db.db() as conn:
            rows = conn.execute(
                "SELECT kind, income_od FROM hosting_ledger WHERE usage_log_id=9003 ORDER BY id"
            ).fetchall()
            self.assertEqual([row[0] for row in rows], ["earn", "refund"])
            self.assertAlmostEqual(sum(row[1] for row in rows), 0.0, places=8)

    def test_mature_rerun_after_refund_and_pending_refund_do_not_duplicate(self):
        now = datetime(2026, 1, 2, 12, 0, 0, tzinfo=db.TZ)
        due_a = self._earn(
            9101, income=4.75, charge=5.0, fee=0.25, state="pending",
            available_at="2026-01-02 12:00:00",
        )
        due_b = self._earn(
            9102, income=3.0, charge=3.0, fee=0.0, fee_rate=0, state="pending",
            available_at="2026-01-02 12:00:00",
        )
        future_c = self._earn(
            9103, income=1.0, charge=1.0, fee=0.0, fee_rate=0, state="pending",
            available_at="2026-01-05 00:00:00",
        )
        before = self._balance()
        self.assertEqual(scheduler._mature_pending(now=now), 2)
        self.assertAlmostEqual(self._balance(), before + 7.75, places=8)
        self.assertEqual(scheduler._mature_pending(now=now), 0)
        self.assertAlmostEqual(self._balance(), before + 7.75, places=8)

        first_refund = self._refund(due_a, "after mature")
        self.assertFalse(first_refund["already_refunded"])
        self.assertAlmostEqual(self._balance(), before + 3.0, places=8)
        again_refund = self._refund(due_a, "after mature retry")
        self.assertTrue(again_refund["already_refunded"])
        self.assertEqual(again_refund["refund_id"], first_refund["refund_id"])
        self.assertAlmostEqual(self._balance(), before + 3.0, places=8)

        # Re-running maturation after a reversal must not re-credit or re-refund.
        self.assertEqual(scheduler._mature_pending(now=now), 0)
        self.assertAlmostEqual(self._balance(), before + 3.0, places=8)

        pending_refund = self._earn(
            9104, income=2.0, charge=2.0, fee=0.0, fee_rate=0,
            state="pending", available_at="2026-01-02 12:00:00",
        )
        pending_first = self._refund(pending_refund, "pending reversal")
        pending_again = self._refund(pending_refund, "pending reversal retry")
        self.assertTrue(pending_again["already_refunded"])
        self.assertEqual(pending_again["refund_id"], pending_first["refund_id"])
        self.assertAlmostEqual(self._balance(), before + 3.0, places=8)
        self.assertEqual(scheduler._mature_pending(now=now), 0)
        self.assertAlmostEqual(self._balance(), before + 3.0, places=8)

        with db.db() as conn:
            rows = {
                int(row["id"]): row
                for row in conn.execute("SELECT * FROM hosting_ledger").fetchall()
            }
            self.assertEqual(rows[due_a]["state"], "available")
            self.assertEqual(rows[due_b]["state"], "available")
            self.assertEqual(rows[future_c]["state"], "pending")
            self.assertEqual(rows[pending_refund]["state"], "voided")
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM hosting_ledger WHERE usage_log_id=9101"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM hosting_ledger WHERE usage_log_id=9104"
                ).fetchone()[0],
                2,
            )


if __name__ == "__main__":
    unittest.main()
