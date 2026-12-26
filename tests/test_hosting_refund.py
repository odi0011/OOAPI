"""Tests for hosting ledger refunds (phase-two item 3)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, platform_db
from app.hosting import (
    HostingLedgerError,
    HostingLedgerNotFound,
    ensure_schema,
    owner_summary,
    record_earn,
    refund_earn,
)


class LedgerRefundTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.conn.execute(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, balance_od REAL NOT NULL DEFAULT 0)"
        )
        self.conn.execute("INSERT INTO users(id, balance_od) VALUES(10, 1.0)")
        self.conn.execute("INSERT INTO users(id, balance_od) VALUES(20, 4.0)")
        self.actor = {"id": 1, "username": "admin"}

    def _add_earn(
        self,
        log_id,
        *,
        owner=20,
        income=9.5,
        charge=10.0,
        fee_rate=5,
        fee=0.5,
        state="available",
        available_at="2026-01-02 00:00:00",
        now="2026-01-01 00:00:00",
    ):
        return record_earn(
            self.conn,
            aid=5,
            owner=owner,
            usage_log_id=log_id,
            charge_od=charge,
            fee_rate=fee_rate,
            fee_od=fee,
            income_od=income,
            state=state,
            available_at=available_at,
            now=now,
        )

    def _rows(self, log_id):
        return self.conn.execute(
            "SELECT * FROM hosting_ledger WHERE usage_log_id=? ORDER BY id",
            (log_id,),
        ).fetchall()

    def _balance(self, uid=20):
        return self.conn.execute(
            "SELECT balance_od FROM users WHERE id=?", (uid,)
        ).fetchone()[0]

    def test_refund_pending_voids_earn_and_refund_without_balance_move(self):
        ledger_id = self._add_earn(
            101, state="pending", available_at="2026-01-03 00:00:00"
        )
        result = refund_earn(
            self.conn,
            ledger_id,
            actor=self.actor,
            reason="  用户投诉  ",
            now="2026-01-02 00:00:00",
        )
        self.assertFalse(result["already_refunded"])
        self.assertEqual(result["ledger_id"], ledger_id)
        self.assertEqual(result["original_state"], "pending")
        self.assertEqual(result["state"], "voided")
        self.assertEqual(result["refund_state"], "voided")
        self.assertAlmostEqual(result["refunded_od"], 9.5, places=8)
        self.assertAlmostEqual(result["income_od"], -9.5, places=8)
        self.assertAlmostEqual(result["fee_od"], -0.5, places=8)
        self.assertAlmostEqual(result["charge_od"], -10.0, places=8)
        self.assertAlmostEqual(result["balance_after"], 4.0, places=8)

        rows = self._rows(101)
        self.assertEqual(len(rows), 2)
        earn, refund = rows
        self.assertEqual(earn["state"], "voided")
        self.assertEqual(refund["kind"], "refund")
        self.assertEqual(refund["state"], "voided")
        self.assertAlmostEqual(refund["charge_od"], -10.0, places=8)
        self.assertAlmostEqual(refund["fee_od"], -0.5, places=8)
        self.assertAlmostEqual(refund["income_od"], -9.5, places=8)
        detail = json.loads(refund["detail_json"])
        self.assertEqual(detail["refund_of"], ledger_id)
        self.assertEqual(detail["original_state"], "pending")
        self.assertEqual(detail["actor"], "admin")
        self.assertEqual(detail["actor_id"], 1)
        self.assertEqual(detail["reason"], "用户投诉")
        self.assertAlmostEqual(self._balance(), 4.0, places=8)

        summary = owner_summary(self.conn, 20)
        self.assertAlmostEqual(summary["pending_od"], 0.0, places=8)
        self.assertAlmostEqual(summary["available_od"], 0.0, places=8)
        self.assertAlmostEqual(summary["total_income_od"], 0.0, places=8)
        self.assertAlmostEqual(summary["total_fee_od"], 0.0, places=8)
        self.assertEqual(summary["entries"], 2)

    def test_refund_available_deducts_balance_can_go_negative_and_nets_summary(self):
        first = self._add_earn(201, owner=20, income=9.5, charge=10.0, fee=0.5)
        second = self._add_earn(
            202, owner=20, income=1.9, charge=2.0, fee_rate=5, fee=0.1
        )
        result = refund_earn(
            self.conn, first, actor=self.actor, reason="已入账后退款"
        )
        self.assertEqual(result["original_state"], "available")
        self.assertEqual(result["state"], "available")
        self.assertEqual(result["refund_state"], "available")
        self.assertAlmostEqual(result["balance_before"], 4.0, places=8)
        self.assertAlmostEqual(result["balance_after"], -5.5, places=8)
        self.assertAlmostEqual(self._balance(), -5.5, places=8)
        rows = self._rows(201)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["state"], "available")
        self.assertEqual(rows[1]["kind"], "refund")
        self.assertEqual(rows[1]["state"], "available")
        self.assertAlmostEqual(rows[1]["income_od"], -9.5, places=8)
        self.assertAlmostEqual(rows[1]["fee_od"], -0.5, places=8)

        summary = owner_summary(self.conn, 20)
        self.assertAlmostEqual(summary["pending_od"], 0.0, places=8)
        self.assertAlmostEqual(summary["available_od"], 1.9, places=8)
        self.assertAlmostEqual(summary["total_income_od"], 1.9, places=8)
        self.assertAlmostEqual(summary["total_fee_od"], 0.1, places=8)
        self.assertEqual(summary["entries"], 3)

        # Refund the second row by usage_log_id; both earn and fee net to zero.
        result2 = refund_earn(
            self.conn,
            usage_log_id=202,
            actor="ops",
            reason="第二笔冲正",
        )
        self.assertEqual(result2["ledger_id"], second)
        self.assertAlmostEqual(result2["balance_after"], -7.4, places=8)
        self.assertAlmostEqual(self._balance(), -7.4, places=8)
        summary = owner_summary(self.conn, 20)
        self.assertAlmostEqual(summary["available_od"], 0.0, places=8)
        self.assertAlmostEqual(summary["total_income_od"], 0.0, places=8)
        self.assertAlmostEqual(summary["total_fee_od"], 0.0, places=8)
        self.assertEqual(summary["entries"], 4)

    def test_refund_repeated_is_idempotent_and_credits_only_once(self):
        ledger_id = self._add_earn(301, owner=20, income=9.5)
        first = refund_earn(self.conn, ledger_id, actor=self.actor, reason="重复测试")
        balance_after_first = self._balance()
        self.assertAlmostEqual(balance_after_first, -5.5, places=8)

        second = refund_earn(self.conn, ledger_id, actor=self.actor, reason="重复测试")
        self.assertTrue(second["already_refunded"])
        self.assertEqual(second["refund_id"], first["refund_id"])
        self.assertAlmostEqual(self._balance(), balance_after_first, places=8)
        self.assertEqual(len(self._rows(301)), 2)

        pending_id = self._add_earn(
            302,
            state="pending",
            available_at="2026-01-03 00:00:00",
        )
        pending_first = refund_earn(
            self.conn, pending_id, actor=self.actor, reason="待结算重复"
        )
        pending_second = refund_earn(
            self.conn, pending_id, actor=self.actor, reason="待结算重复"
        )
        self.assertTrue(pending_second["already_refunded"])
        self.assertEqual(pending_second["refund_id"], pending_first["refund_id"])
        self.assertEqual(len(self._rows(302)), 2)
        self.assertAlmostEqual(self._balance(), balance_after_first, places=8)

        with self.assertRaises(HostingLedgerError):
            refund_earn(self.conn, ledger_id, actor=self.actor, reason="   ")

    def test_refund_errors_for_missing_non_earn_voided_and_bad_input(self):
        pending_id = self._add_earn(
            401, state="pending", available_at="2026-01-03 00:00:00"
        )
        with self.assertRaises(HostingLedgerNotFound):
            refund_earn(self.conn, 99999, actor=self.actor, reason="不存在")
        with self.assertRaises(HostingLedgerNotFound):
            refund_earn(
                self.conn, usage_log_id=99999, actor=self.actor, reason="不存在"
            )
        with self.assertRaises(HostingLedgerError):
            refund_earn(self.conn, pending_id, actor=self.actor, reason=None)

        for bad_reason in (None, "", "   ", 123):
            with self.subTest(reason=bad_reason):
                with self.assertRaises(HostingLedgerError):
                    refund_earn(
                        self.conn, pending_id, actor=self.actor, reason=bad_reason
                    )
        with self.assertRaises(HostingLedgerError):
            refund_earn(self.conn, pending_id, actor=None, reason="缺操作者")
        with self.assertRaises(HostingLedgerError):
            refund_earn(
                self.conn,
                pending_id,
                usage_log_id=999,
                actor=self.actor,
                reason="参数不一致",
            )
        self.assertEqual(self._rows(401)[0]["state"], "pending")
        self.assertEqual(len(self._rows(401)), 1)

        self.conn.execute(
            """INSERT INTO hosting_ledger(
                   aid, owner, usage_log_id, kind, charge_od, fee_rate,
                   fee_od, income_od, state, available_at, created_at
               ) VALUES(5, 20, 402, 'fee', 1, 0, 1, 0, 'available',
                        '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
        )
        fee_id = self.conn.execute(
            "SELECT id FROM hosting_ledger WHERE usage_log_id=402"
        ).fetchone()[0]
        with self.assertRaises(HostingLedgerError):
            refund_earn(self.conn, fee_id, actor=self.actor, reason="非收益行")

        voided_id = self._add_earn(403, state="voided")
        with self.assertRaises(HostingLedgerError):
            refund_earn(self.conn, voided_id, actor=self.actor, reason="已作废")


class RefundApiTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self._patch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = {
            "id": 1,
            "username": "admin",
            "role": "superadmin",
            "permissions": [],
        }
        self.viewer = {
            "id": 2,
            "username": "viewer",
            "role": "viewer",
            "permissions": ["accounts:read"],
        }
        with db.db() as c:
            c.execute(
                "INSERT INTO users(id,username,role,password_hash,created_at,updated_at,balance_od) "
                "VALUES(?,?,?,'','','',?)",
                (1, "admin", "superadmin", 0.0),
            )
            c.execute(
                "INSERT INTO users(id,username,role,password_hash,created_at,updated_at,balance_od) "
                "VALUES(?,?,?,'','','',?)",
                (2, "viewer", "viewer", 4.0),
            )
        self.user = self.admin
        self._patch(
            patch.dict(
                main.app.dependency_overrides,
                {auth.get_current_user: lambda: self.user},
            )
        )
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _add_earn(self, log_id, *, state="pending", owner=2, income=9.5):
        with db.db() as c:
            return record_earn(
                c,
                aid=5,
                owner=owner,
                usage_log_id=log_id,
                charge_od=10.0,
                fee_rate=5,
                fee_od=0.5,
                income_od=income,
                state=state,
                available_at="2026-01-03 00:00:00",
                now="2026-01-01 00:00:00",
            )

    def _audits(self):
        with db.db() as c:
            return c.execute(
                "SELECT * FROM audit_logs WHERE action='hosting_ledger_refund' ORDER BY id"
            ).fetchall()

    def _balance(self, uid=2):
        with db.db() as c:
            return c.execute(
                "SELECT balance_od FROM users WHERE id=?", (uid,)
            ).fetchone()[0]

    def _post(self, ledger_id, body, user=None):
        if user is not None:
            self.user = user
        return self.client.post(f"/api/hosting/ledger/{ledger_id}/refund", json=body)

    def test_admin_refund_pending_returns_state_and_writes_audit(self):
        ledger_id = self._add_earn(501, state="pending")
        res = self._post(ledger_id, {"reason": "  用户投诉退款  "})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["ledger_id"], ledger_id)
        self.assertEqual(data["original_state"], "pending")
        self.assertEqual(data["state"], "voided")
        self.assertEqual(data["refund_state"], "voided")
        self.assertFalse(data["already_refunded"])
        self.assertAlmostEqual(data["refunded_od"], 9.5, places=8)
        self.assertAlmostEqual(data["income_od"], -9.5, places=8)
        self.assertAlmostEqual(data["balance_after"], 4.0, places=8)
        self.assertAlmostEqual(self._balance(), 4.0, places=8)

        with db.db() as c:
            rows = c.execute(
                "SELECT kind, state, income_od FROM hosting_ledger WHERE usage_log_id=501 ORDER BY id"
            ).fetchall()
            self.assertEqual([(r["kind"], r["state"]) for r in rows], [
                ("earn", "voided"),
                ("refund", "voided"),
            ])
            self.assertAlmostEqual(rows[1]["income_od"], -9.5, places=8)

        audits = self._audits()
        self.assertEqual(len(audits), 1)
        audit = audits[0]
        self.assertEqual(audit["user_id"], 1)
        self.assertEqual(audit["username"], "admin")
        self.assertEqual(audit["target_type"], "hosting_ledger")
        self.assertEqual(audit["target_id"], str(ledger_id))
        self.assertEqual(audit["category"], "mutate")
        self.assertTrue(audit["created_at"])
        self.assertIn("用户投诉退款", audit["summary"])
        details = json.loads(audit["details_json"])
        self.assertEqual(details["ledger_id"], ledger_id)
        self.assertEqual(details["refund_id"], data["refund_id"])
        self.assertEqual(details["usage_log_id"], 501)
        self.assertEqual(details["reason"], "用户投诉退款")
        self.assertEqual(details["original_state"], "pending")
        self.assertEqual(details["refund_state"], "voided")
        self.assertAlmostEqual(details["refunded_od"], 9.5, places=8)
        self.assertAlmostEqual(details["income_od"], -9.5, places=8)
        self.assertFalse(details["already_refunded"])

        # Repeated POST is idempotent and still recorded as an audited action.
        again = self._post(ledger_id, {"reason": "用户投诉退款"})
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["already_refunded"])
        self.assertEqual(again.json()["refund_id"], data["refund_id"])
        with db.db() as c:
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_ledger WHERE usage_log_id=501"
                ).fetchone()[0],
                2,
            )
        self.assertAlmostEqual(self._balance(), 4.0, places=8)
        audits = self._audits()
        self.assertEqual(len(audits), 2)
        self.assertTrue(json.loads(audits[1]["details_json"])["already_refunded"])

    def test_admin_refund_available_deducts_into_negative_balance(self):
        ledger_id = self._add_earn(601, state="available")
        res = self._post(ledger_id, {"reason": "已入账退款"})
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["original_state"], "available")
        self.assertEqual(data["refund_state"], "available")
        self.assertAlmostEqual(data["balance_before"], 4.0, places=8)
        self.assertAlmostEqual(data["balance_after"], -5.5, places=8)
        self.assertAlmostEqual(self._balance(), -5.5, places=8)
        with db.db() as c:
            summary = owner_summary(c, 2)
            self.assertAlmostEqual(summary["available_od"], 0.0, places=8)
            self.assertAlmostEqual(summary["total_income_od"], 0.0, places=8)
            self.assertAlmostEqual(summary["total_fee_od"], 0.0, places=8)
        self.assertEqual(len(self._audits()), 1)

    def test_non_admin_forbidden_and_reason_required_without_side_effects(self):
        ledger_id = self._add_earn(701, state="pending")
        forbidden = self._post(
            ledger_id, {"reason": "普通用户尝试"}, user=self.viewer
        )
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

        self.user = self.admin
        for body in ({}, {"reason": ""}, {"reason": "   "}, {"reason": 123}):
            with self.subTest(body=body):
                res = self._post(ledger_id, body)
                self.assertEqual(res.status_code, 422, res.text)
                self.assertEqual(res.json()["detail"], "请填写冲正理由")

        with db.db() as c:
            rows = c.execute(
                "SELECT kind, state FROM hosting_ledger WHERE usage_log_id=701"
            ).fetchall()
            self.assertEqual([(r["kind"], r["state"]) for r in rows], [("earn", "pending")])
        self.assertEqual(self._audits(), [])
        self.assertAlmostEqual(self._balance(), 4.0, places=8)

    def test_refund_endpoint_maps_missing_and_non_earn_errors(self):
        missing = self._post(99999, {"reason": "不存在"})
        self.assertEqual(missing.status_code, 404, missing.text)
        with db.db() as c:
            cursor = c.execute(
                """INSERT INTO hosting_ledger(
                       aid, owner, usage_log_id, kind, charge_od, fee_rate,
                       fee_od, income_od, state, available_at, created_at
                   ) VALUES(5, 2, 801, 'fee', 1, 0, 1, 0, 'available',
                            '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
            )
            fee_id = cursor.lastrowid
        non_earn = self._post(fee_id, {"reason": "非收益行"})
        self.assertEqual(non_earn.status_code, 409, non_earn.text)
        self.assertEqual(self._audits(), [])


if __name__ == "__main__":
    unittest.main()
