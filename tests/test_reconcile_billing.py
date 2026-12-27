"""Tests for the read-only aggregate billing reconciliation report/CLI."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app import billing_audit, db, gateway_db, platform_db

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

import reconcile_billing  # noqa: E402

SCRIPT = DEPLOY / "reconcile_billing.py"


class AuditBase(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            db, DATA_DIR=self.scratch, DB_PATH=self.scratch / "panel.db"
        ))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.now_dt = datetime(2026, 1, 15, 12, 0, 0, tzinfo=db.TZ)
        self.now_epoch = int(self.now_dt.timestamp())

    def _report(self, now=None):
        return billing_audit.collect_report(
            db.DB_PATH, now=self.now_dt if now is None else now
        )

    @staticmethod
    def _checks(report):
        return {item["id"]: item for item in report["checks"]}

    @staticmethod
    def _subs(check):
        return {item["id"]: item for item in check["subchecks"]}

    def _user(self, uid=1, balance=0.0, username="alice"):
        with db.db() as conn:
            conn.execute(
                """INSERT INTO users(id, username, password_hash, role, permissions,
                   enabled, created_at, updated_at, balance_od)
                   VALUES(?,?,?,?,?,1,?,?,?)""",
                (uid, username, "x", "viewer", "[]", "2026-01-01 00:00:00",
                 "2026-01-01 00:00:00", balance),
            )


class CleanReportTests(AuditBase):
    def test_clean_db_ok_and_cli_exit_zero(self):
        self._user(1, 0.0)
        platform_db.adjust_user_balance(1, 10.0, operator_name="admin")
        report = self._report()
        self.assertEqual(report["overall_status"], "ok", report)
        self.assertEqual(report["exit_code"], 0)
        self.assertTrue(all(c["status"] == "ok" for c in report["checks"]))
        self.assertEqual(report["summary"]["fail"], 0)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = reconcile_billing.main([
                "--db", str(db.DB_PATH), "--now", str(self.now_epoch),
                "--format", "json",
            ])
        self.assertEqual(code, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["overall_status"], "ok")
        self.assertEqual(parsed["mode"], "read_only")

    def test_missing_database_returns_error_exit_three_without_creating_file(self):
        missing = self.scratch / "missing.db"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = reconcile_billing.main(["--db", str(missing)])
        self.assertEqual(code, 3)
        self.assertFalse(missing.exists())
        self.assertIn("FileNotFoundError", err.getvalue())

    def test_wallet_reconciles_redeem_usage_and_hosting_credit(self):
        self._user(1, 19.75)
        with db.db() as conn:
            conn.execute(
                """INSERT INTO redeem_logs(code_id, code, user_id, username,
                   amount_od, balance_before, balance_after, created_at)
                   VALUES(NULL, 'redacted', 1, 'alice', 20, 0, 20,
                          '2026-01-01 00:00:00')"""
            )
            conn.execute(
                """INSERT INTO gateway_usage_logs(
                     request_id, key_id, user_id, group_id, account_id, protocol,
                     model, prompt_tokens, completion_tokens, cost_od,
                     upstream_cost_od, profit_od, status_code, created_at,
                     price_snapshot)
                   VALUES('u1', 1, 1, 1, 1, 'openai', 'm', 10, 5, 5.0,
                          0, 5.0, 200, '2026-01-01 00:00:00', '{}')"""
            )
            conn.execute(
                """INSERT INTO hosting_ledger(
                     aid, owner, usage_log_id, kind, charge_od, fee_rate,
                     fee_od, income_od, state, available_at, created_at,
                     detail_json)
                   VALUES(1, 1, 1, 'earn', 5.0, 5, 0.25, 4.75, 'available',
                          '2026-01-02 00:00:00', '2026-01-01 00:00:00', '{}')"""
            )
        report = self._report()
        self.assertEqual(report["overall_status"], "ok", report)
        wallet = self._checks(report)["wallet_conservation"]
        self.assertEqual(wallet["status"], "ok")
        self.assertEqual(wallet["metrics"]["difference_od"], 0.0)
        self.assertEqual(wallet["metrics"]["users_mismatched"], 0)
        self.assertEqual(report["exit_code"], 0)

    def test_insufficient_flow_history_warns_with_exit_one(self):
        self._user(1, 42.0, username="secret-wallet-marker")
        report = self._report()
        self.assertEqual(report["overall_status"], "warn")
        self.assertEqual(report["exit_code"], 1)
        wallet = self._checks(report)["wallet_conservation"]
        self.assertEqual(wallet["status"], "warn")
        sub = self._subs(wallet)["wallet_flows_vs_balances"]
        self.assertEqual(sub["reason"], "insufficient_flow_history")
        self.assertEqual(sub["metrics"]["difference_od"], 42.0)
        text = json.dumps(report, ensure_ascii=False) + billing_audit.format_text(report)
        self.assertNotIn("secret-wallet-marker", text)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = reconcile_billing.main([
                "--db", str(db.DB_PATH), "--now", str(self.now_epoch),
                "--format", "text",
            ])
        self.assertEqual(code, 1)
        self.assertIn("WARN", out.getvalue())


class BadDataDetectionTests(AuditBase):
    def test_bad_holds_and_usage_logs_detected_as_fail_without_leaking_ids(self):
        self._user(1, 0.0, username="secret-user-marker-xyz")
        with db.db() as conn:
            conn.execute(
                """INSERT INTO account_groups(id, name, description, visibility,
                   allowed_models, strategy, enabled, created_at, updated_at)
                   VALUES(1, 'group', '', 'public', '[]', 'smart', 1,
                          '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
            )
            conn.execute(
                """INSERT INTO gateway_keys(id, user_id, group_id, name, key_prefix,
                   key_hash, allowed_ips, allowed_models, used_od, enabled,
                   created_at, updated_at)
                   VALUES(1, 1, 1, 'secret-key-name', 'sk-secret-marker',
                          'hash-secret-marker', '[]', '[]', 0, 1,
                          '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
            )
            conn.execute("DROP INDEX IF EXISTS idx_gw_logs_request_id")
            conn.execute(
                """INSERT INTO gateway_charge_holds(request_id, key_id, user_id,
                   group_id, amount_od, expires_at)
                   VALUES('bad-expired', 1, 1, 1, 1.5, ?),
                         ('settled-1', 1, 1, 1, 0.8, ?)""",
                (self.now_epoch - 7200, self.now_epoch + 100),
            )
            rows = [
                ("settled-1", 10, 5, 0.3, 200, '{"stream_failure":{"status_code":499}}'),
                ("dup-1", 10, 5, 0.1, 200, None),
                ("dup-1", 10, 5, 0.2, 200, None),
                ("neg-1", -5, 0, -1.0, 400, None),
                ("zero-1", 10, 5, 0.0, 200,
                 '{"sale":{"input_per_m":1,"output_per_m":2}}'),
                ("failpos-1", 10, 5, 0.5, 500, None),
                ("partial-1", 10, 5, 0.1, 499,
                 '{"stream_failure":{"status_code":499}}'),
                ("badsnap-1", 10, 5, 0.2, 200, "{not-json"),
            ]
            for request_id, prompt, completion, cost, status, snapshot in rows:
                conn.execute(
                    """INSERT INTO gateway_usage_logs(
                         request_id, key_id, user_id, group_id, account_id,
                         protocol, model, prompt_tokens, completion_tokens,
                         cost_od, upstream_cost_od, profit_od, status_code,
                         created_at, price_snapshot)
                       VALUES(?, 1, 1, 1, 1, 'openai', 'm', ?, ?, ?, 0, 0, ?,
                              '2026-01-01 00:00:00', ?)""",
                    (request_id, prompt, completion, cost, status, snapshot),
                )
        report = self._report()
        self.assertEqual(report["overall_status"], "fail")
        self.assertEqual(report["exit_code"], 2)
        checks = self._checks(report)
        self.assertEqual(checks["holds"]["status"], "fail")
        holds = self._subs(checks["holds"])
        self.assertEqual(holds["expired_gateway_holds"]["status"], "fail")
        self.assertEqual(
            holds["expired_gateway_holds"]["metrics"]["expired_beyond_grace_count"], 1
        )
        self.assertEqual(holds["settled_residual_gateway_holds"]["status"], "fail")
        self.assertEqual(holds["hold_vs_settlement_difference"]["status"], "fail")
        self.assertEqual(holds["hold_vs_settlement_difference"]["metrics"]["matched_count"], 1)
        self.assertAlmostEqual(
            holds["hold_vs_settlement_difference"]["metrics"]["net_diff_od"], 0.5, places=8
        )

        self.assertEqual(checks["usage_logs"]["status"], "fail")
        usage = self._subs(checks["usage_logs"])
        self.assertEqual(usage["duplicate_request_id"]["status"], "fail")
        self.assertEqual(usage["duplicate_request_id"]["metrics"]["duplicate_extra_rows"], 1)
        self.assertEqual(usage["negative_amount_or_tokens"]["status"], "fail")
        self.assertEqual(usage["success_with_zero_cost"]["status"], "fail")
        self.assertEqual(usage["failure_with_positive_cost"]["status"], "fail")
        self.assertEqual(
            usage["failure_with_positive_cost"]["metrics"]["documented_partial_stream_rows"], 1
        )
        self.assertEqual(
            usage["failure_with_positive_cost"]["metrics"]["unexplained_non_success_positive_cost_rows"],
            1,
        )
        self.assertEqual(usage["price_snapshot_presence"]["status"], "fail")
        self.assertEqual(
            usage["price_snapshot_presence"]["metrics"]["invalid_json_rows"], 1
        )

        serialized = json.dumps(report, ensure_ascii=False) + billing_audit.format_text(report)
        for forbidden in (
            "settled-1", "bad-expired", "dup-1", "secret-user-marker-xyz",
            "sk-secret-marker", "hash-secret-marker", "secret-key-name",
        ):
            self.assertNotIn(forbidden, serialized)

        result = subprocess.run(
            [
                sys.executable, str(SCRIPT), "--db", str(db.DB_PATH),
                "--now", str(self.now_epoch), "--format", "json",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["overall_status"], "fail")
        self.assertEqual(payload["exit_code"], 2)

        result_text = subprocess.run(
            [
                sys.executable, str(SCRIPT), "--db", str(db.DB_PATH),
                "--now", str(self.now_epoch), "--format", "text",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(result_text.returncode, 2, result_text.stderr)
        self.assertIn("FAIL", result_text.stdout)

    def test_bad_refund_records_detected(self):
        self._user(10, 0.0)
        with db.db() as conn:
            conn.execute(
                """INSERT INTO hosting_ledger(
                     aid, owner, usage_log_id, kind, charge_od, fee_rate,
                     fee_od, income_od, state, available_at, created_at,
                     detail_json)
                   VALUES(1, 10, 101, 'earn', 10.0, 5, 0.5, 9.5,
                          'available', '2026-01-01 00:00:00',
                          '2026-01-01 00:00:00', '{}')"""
            )
            earn_id = conn.execute(
                "SELECT id FROM hosting_ledger WHERE usage_log_id=101 AND kind='earn'"
            ).fetchone()[0]
            detail_a = json.dumps({
                "refund_of": earn_id, "original_state": "available",
                "usage_log_id": 101,
            })
            detail_b = json.dumps({
                "refund_of": earn_id, "original_state": "available",
                "usage_log_id": 201,
            })
            detail_c = json.dumps({
                "refund_of": 999, "original_state": "available",
                "usage_log_id": 103,
            })
            conn.execute(
                """INSERT INTO hosting_ledger(
                     aid, owner, usage_log_id, kind, charge_od, fee_rate,
                     fee_od, income_od, state, available_at, created_at,
                     detail_json)
                   VALUES(1, 10, 101, 'refund', -11.0, 5, -0.55, -10.45,
                          'available', '2026-01-02 00:00:00',
                          '2026-01-02 00:00:00', ?),
                         (1, 10, 201, 'refund', -1.0, 5, -0.05, -0.95,
                          'voided', '2026-01-02 00:00:00',
                          '2026-01-02 00:00:00', ?),
                         (1, 10, 103, 'refund', -1.0, 5, -0.05, -0.95,
                          'available', '2026-01-02 00:00:00',
                          '2026-01-02 00:00:00', ?)""",
                (detail_a, detail_b, detail_c),
            )
        report = self._report()
        self.assertEqual(report["overall_status"], "fail")
        refunds = self._checks(report)["refunds"]
        self.assertEqual(refunds["status"], "fail")
        metrics = refunds["metrics"]
        self.assertEqual(metrics["refund_count"], 3)
        self.assertEqual(metrics["orphan_refund_rows"], 1)
        self.assertEqual(metrics["duplicate_refund_groups"], 1)
        self.assertEqual(metrics["over_refund_groups"], 1)
        self.assertGreater(metrics["over_refund_excess_charge_od"], 0)
        self.assertGreater(metrics["over_refund_excess_income_od"], 0)
        self.assertEqual(metrics["state_mismatch_rows"], 1)
        self.assertGreaterEqual(metrics["usage_link_mismatch_rows"], 1)
        subs = self._subs(refunds)
        for name in (
            "refund_correspondence", "refund_not_exceeding_original",
            "duplicate_refunds", "refund_state_and_sign",
        ):
            self.assertEqual(subs[name]["status"], "fail", name)
        # Hosting ledger also checks reversal-to-original linkage.
        hosting = self._checks(report)["hosting_ledger"]
        self.assertEqual(
            self._subs(hosting)["reversal_original_linkage"]["status"], "fail"
        )

    def test_bad_hosting_ledger_detected_with_state_totals(self):
        self._user(1, 0.0)
        with db.db() as conn:
            conn.execute(
                """INSERT INTO gateway_usage_logs(
                     id, request_id, key_id, user_id, group_id, account_id,
                     protocol, model, prompt_tokens, completion_tokens,
                     cost_od, upstream_cost_od, profit_od, status_code,
                     created_at, price_snapshot)
                   VALUES(1, 'u1', 1, 1, 1, 1, 'openai', 'm', 10, 5, 8.0,
                          0, 8.0, 200, '2026-01-01 00:00:00', '{}')"""
            )
            rows = [
                (1, "earn", 10.0, 5, 1.0, 9.0, "available",
                 "2026-01-14 12:00:00"),
                (2, "earn", 2.0, 5, 0.1, 1.9, "pending",
                 "2026-01-15 10:00:00"),
                (3, "earn", 1.0, 0, 0.0, 1.0, "pending", ""),
                (4, "earn", 1.0, 0, 0.0, 1.0, "pending",
                 "2026-01-16 00:00:00"),
                (5, "earn", 5.0, 5, 0.25, 4.75, "voided",
                 "2026-01-01 00:00:00"),
            ]
            for log_id, kind, charge, rate, fee, income, state, available in rows:
                conn.execute(
                    """INSERT INTO hosting_ledger(
                         aid, owner, usage_log_id, kind, charge_od, fee_rate,
                         fee_od, income_od, state, available_at, created_at,
                         detail_json)
                       VALUES(1, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')""",
                    (log_id, kind, charge, rate, fee, income, state,
                     available, "2026-01-01 00:00:00"),
                )
        report = self._report()
        self.assertEqual(report["overall_status"], "fail")
        hosting = self._checks(report)["hosting_ledger"]
        self.assertEqual(hosting["status"], "fail")
        metrics = hosting["metrics"]
        self.assertEqual(metrics["by_state"]["pending"]["count"], 3)
        self.assertAlmostEqual(metrics["by_state"]["pending"]["income_od"], 3.9, places=8)
        self.assertAlmostEqual(metrics["by_state"]["available"]["income_od"], 9.0, places=8)
        self.assertAlmostEqual(metrics["by_state"]["voided"]["income_od"], 4.75, places=8)
        subs = self._subs(hosting)
        self.assertEqual(subs["pending_due_not_matured"]["status"], "fail")
        self.assertEqual(subs["pending_due_not_matured"]["metrics"]["overdue_beyond_grace_count"], 1)
        self.assertEqual(subs["pending_invalid_available_at"]["status"], "fail")
        self.assertEqual(subs["fee_rate_consistency"]["status"], "fail")
        self.assertEqual(subs["charge_vs_usage_cost"]["status"], "fail")
        self.assertEqual(
            subs["unlinked_earn_rows"]["status"], "warn"
        )
        self.assertEqual(subs["unlinked_earn_rows"]["metrics"]["unlinked_earn_rows"], 4)

    def test_wallet_flow_mismatch_detected_as_fail(self):
        self._user(1, 50.0, username="wallet-secret-user")
        with db.db() as conn:
            conn.execute(
                """INSERT INTO redeem_logs(code_id, code, user_id, username,
                   amount_od, balance_before, balance_after, created_at)
                   VALUES(NULL, 'redacted', 1, 'wallet-secret-user', 10, 0, 10,
                          '2026-01-01 00:00:00')"""
            )
            conn.execute(
                """INSERT INTO gateway_usage_logs(
                     request_id, key_id, user_id, group_id, account_id, protocol,
                     model, prompt_tokens, completion_tokens, cost_od,
                     upstream_cost_od, profit_od, status_code, created_at,
                     price_snapshot)
                   VALUES('u1', 1, 1, 1, 1, 'openai', 'm', 10, 5, -5.0,
                          0, 0, 400, '2026-01-01 00:00:00', '{}')"""
            )
            conn.execute(
                """INSERT INTO audit_logs(user_id, username, category, action,
                   target_type, target_id, summary, details_json, created_at)
                   VALUES(1, 'admin', 'mutate', 'balance_adjust', 'user', '1',
                          'adjust', ?, '2026-01-01 00:00:00')""",
                (json.dumps({"before_od": 0, "after_od": 2, "delta_od": 2,
                             "target_user": "wallet-secret-user"}),),
            )
        # Usage row uses a negative cost here to also exercise negative-cost
        # detection; wallet expected = 10 + 2 - (-5) = 17, actual is 50.
        report = self._report()
        wallet = self._checks(report)["wallet_conservation"]
        self.assertEqual(wallet["status"], "fail")
        sub = self._subs(wallet)["wallet_flows_vs_balances"]
        self.assertEqual(sub["reason"], "observed_flow_mismatch")
        self.assertEqual(sub["metrics"]["users_mismatched"], 1)
        self.assertAlmostEqual(sub["metrics"]["difference_od"], 33.0, places=8)
        self.assertEqual(report["exit_code"], 2)
        serialized = json.dumps(report, ensure_ascii=False) + billing_audit.format_text(report)
        self.assertNotIn("wallet-secret-user", serialized)

    def test_report_is_read_only_and_does_not_mutate_bad_rows(self):
        self._user(1, 5.0)
        with db.db() as conn:
            conn.execute(
                """INSERT INTO hosting_ledger(
                     aid, owner, usage_log_id, kind, charge_od, fee_rate,
                     fee_od, income_od, state, available_at, created_at,
                     detail_json)
                   VALUES(1, 1, 1, 'earn', 1.0, 0, 0, 1.0, 'pending',
                          '2026-01-15 10:00:00', '2026-01-01 00:00:00', '{}')"""
            )
        report = self._report()
        self.assertEqual(report["overall_status"], "fail")
        with db.db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM hosting_ledger").fetchone()[0], 1
            )
            # The report itself carries no timestamps tied to execution, so a
            # second report sees identical results; nothing was repaired/deleted.
            first_json = json.dumps(report, sort_keys=True)
        second = self._report()
        self.assertEqual(
            json.dumps(second, sort_keys=True), first_json
        )


class SuccessZeroCostClassificationTests(AuditBase):
    @staticmethod
    def _insert_usage(conn, request_id, *, prompt, completion, cost, status,
                      snapshot, model="m"):
        conn.execute(
            """INSERT INTO gateway_usage_logs(
                 request_id, key_id, user_id, group_id, account_id, protocol,
                 model, prompt_tokens, completion_tokens, cost_od,
                 upstream_cost_od, profit_od, status_code, created_at,
                 price_snapshot)
               VALUES(?, 1, 1, 1, 1, 'openai', ?, ?, ?, ?, 0, 0, ?,
                      '2026-01-01 00:00:00', ?)""",
            (request_id, model, prompt, completion, cost, status, snapshot),
        )

    def test_positive_price_snapshot_zero_cost_fails(self):
        self._user(1, 0.0)
        snapshot = json.dumps({
            "version": 2,
            "factor": 1,
            "market": {"input_per_m": 1, "output_per_m": 2,
                       "cache_read_per_m": 0, "cache_write_per_m": 0},
            "sale": {"input_per_m": 1, "output_per_m": 2,
                     "cache_read_per_m": 0, "cache_write_per_m": 0},
        })
        with db.db() as conn:
            self._insert_usage(
                conn, "positive-zero", prompt=10, completion=5, cost=0.0,
                status=200, snapshot=snapshot,
            )
        report = self._report()
        sub = self._subs(self._checks(report)["usage_logs"])["success_with_zero_cost"]
        self.assertEqual(sub["status"], "fail")
        self.assertEqual(sub["metrics"]["positive_price_rows"], 1)
        self.assertEqual(sub["metrics"]["zero_cost_no_snapshot_rows"], 0)
        self.assertEqual(report["overall_status"], "fail")
        self.assertEqual(report["exit_code"], 2)

    def test_missing_snapshot_zero_cost_warns_as_historical_gap(self):
        self._user(1, 0.0)
        with db.db() as conn:
            self._insert_usage(
                conn, "historical-zero", prompt=10, completion=5, cost=0.0,
                status=200, snapshot=None,
            )
            # Keep missing price_snapshot ratio at 1/11 (~9%) so the separate
            # snapshot-presence check only warns instead of failing.
            for index in range(10):
                self._insert_usage(
                    conn, f"dummy-{index}", prompt=0, completion=0, cost=0.0,
                    status=400, snapshot="{}",
                )
        report = self._report()
        usage = self._checks(report)["usage_logs"]
        sub = self._subs(usage)["success_with_zero_cost"]
        self.assertEqual(sub["status"], "warn")
        self.assertEqual(sub["metrics"]["rows"], 1)
        self.assertEqual(sub["metrics"]["zero_cost_no_snapshot_rows"], 1)
        self.assertEqual(sub["metrics"]["positive_price_rows"], 0)
        note_text = " ".join(usage["notes"])
        self.assertIn("historical pricing gap", note_text)
        self.assertIn("manual confirmation", note_text)
        self.assertIn("not evidence of a current undercharge", note_text)
        self.assertEqual(report["overall_status"], "warn")
        self.assertEqual(report["exit_code"], 1)

    def test_zero_cost_zero_tokens_ok_and_counted_separately(self):
        self._user(1, 0.0)
        snapshot = json.dumps({
            "sale": {"input_per_m": 1, "output_per_m": 2,
                     "cache_read_per_m": 0, "cache_write_per_m": 0},
        })
        with db.db() as conn:
            self._insert_usage(
                conn, "no-token-zero", prompt=0, completion=0, cost=0.0,
                status=200, snapshot=snapshot,
            )
        report = self._report()
        sub = self._subs(self._checks(report)["usage_logs"])["success_with_zero_cost"]
        self.assertEqual(sub["status"], "ok")
        self.assertEqual(sub["metrics"]["zero_cost_no_token_rows"], 1)
        self.assertEqual(sub["metrics"]["positive_price_rows"], 0)
        self.assertEqual(sub["metrics"]["zero_cost_no_snapshot_rows"], 0)
        self.assertEqual(report["overall_status"], "ok")
        self.assertEqual(report["exit_code"], 0)

    def test_zero_cost_free_snapshot_and_free_model_ok(self):
        self._user(1, 0.0)
        free_snapshot = json.dumps({
            "version": 2,
            "factor": 0,
            "market": {"input_per_m": 1, "output_per_m": 2,
                       "cache_read_per_m": 0, "cache_write_per_m": 0},
            "sale": {"input_per_m": 0, "output_per_m": 0,
                     "cache_read_per_m": 0, "cache_write_per_m": 0},
        })
        with db.db() as conn:
            self._insert_usage(
                conn, "free-factor-zero", prompt=10, completion=5, cost=0.0,
                status=200, snapshot=free_snapshot,
            )
            self._insert_usage(
                conn, "free-model", prompt=10, completion=5, cost=0.0,
                status=200, snapshot="{}", model="deepseek-v4-flash-free",
            )
        report = self._report()
        sub = self._subs(self._checks(report)["usage_logs"])["success_with_zero_cost"]
        self.assertEqual(sub["status"], "ok")
        self.assertEqual(sub["metrics"]["zero_cost_free_snapshot_rows"], 2)
        self.assertEqual(sub["metrics"]["zero_sale_positive_market_rows"], 1)
        self.assertEqual(sub["metrics"]["positive_price_rows"], 0)
        self.assertEqual(sub["metrics"]["zero_cost_no_snapshot_rows"], 0)
        self.assertEqual(report["overall_status"], "ok")
        self.assertEqual(report["exit_code"], 0)

    def test_zero_sale_positive_market_historical_config_is_counted_no_backcharge(self):
        self._user(1, 0.0)
        historical_snapshot = json.dumps({
            "version": 2,
            "factor": 1,
            "market": {"input_per_m": 1.5, "output_per_m": 2.5,
                       "cache_read_per_m": 0.5, "cache_write_per_m": 0},
            "sale": {"input_per_m": 0, "output_per_m": 0,
                     "cache_read_per_m": 0, "cache_write_per_m": 0},
            "cost": {"input_per_m": 0, "output_per_m": 0,
                     "cache_read_per_m": 0, "cache_write_per_m": 0},
        })
        with db.db() as conn:
            self._insert_usage(
                conn, "historical-retail-zero", prompt=1000, completion=500,
                cost=0.0, status=200, snapshot=historical_snapshot,
                model="deepseek-flash",
            )
        report = self._report()
        usage = self._checks(report)["usage_logs"]
        sub = self._subs(usage)["success_with_zero_cost"]
        self.assertEqual(sub["status"], "ok")
        self.assertEqual(sub["metrics"]["zero_sale_positive_market_rows"], 1)
        self.assertEqual(sub["metrics"]["positive_price_rows"], 0)
        note_text = " ".join(usage["notes"])
        self.assertIn("historical retail-price configuration", note_text)
        self.assertIn("not back-charged", note_text)
        self.assertEqual(report["overall_status"], "ok")
        self.assertEqual(report["exit_code"], 0)


class PriceSnapshotEraTests(AuditBase):
    @staticmethod
    def _insert(
        conn, request_id, *, created_at, status=200, cost=1.0,
        snapshot=None, prompt=10,
    ):
        conn.execute(
            """INSERT INTO gateway_usage_logs(
                 request_id, key_id, user_id, group_id, account_id, protocol,
                 model, prompt_tokens, completion_tokens, cost_od,
                 upstream_cost_od, profit_od, status_code, created_at,
                 price_snapshot)
               VALUES(?, 1, 1, 1, 1, 'openai', 'm', ?, 0, ?, 0, 0, ?, ?, ?)""",
            (request_id, prompt, cost, status, created_at, snapshot),
        )

    def test_era_layers_before_after_and_missing_failure(self):
        self._user(1, 0.0)
        with db.db() as conn:
            self._insert(
                conn, "era-anchor", created_at="2026-01-10 00:00:00",
                snapshot="{}",
            )
            self._insert(
                conn, "before-era", created_at="2026-01-09 23:59:59",
                snapshot=None,
            )
            self._insert(
                conn, "after-era-1", created_at="2026-01-10 00:00:00",
                snapshot=None,
            )
            self._insert(
                conn, "after-era-2", created_at="2026-01-11 00:00:00",
                snapshot="",
            )
            self._insert(
                conn, "failure-missing", created_at="2026-01-12 00:00:00",
                status=500, cost=0.0, snapshot=None,
            )
        report = self._report()
        sub = self._subs(self._checks(report)["usage_logs"])["price_snapshot_presence"]
        self.assertEqual(sub["status"], "warn")
        self.assertEqual(sub["metrics"]["invalid_json_rows"], 0)
        self.assertEqual(sub["metrics"]["missing_success_before_snapshot_era"], 1)
        self.assertEqual(sub["metrics"]["missing_success_after_snapshot_era"], 2)
        self.assertEqual(sub["metrics"]["missing_failure_rows"], 1)

    def test_only_before_era_and_failure_missing_is_ok(self):
        self._user(1, 0.0)
        with db.db() as conn:
            self._insert(
                conn, "era-anchor", created_at="2026-01-10 00:00:00",
                snapshot="{}",
            )
            self._insert(
                conn, "before-era", created_at="2026-01-09 23:59:59",
                snapshot=None,
            )
            self._insert(
                conn, "failure-missing", created_at="2026-01-12 00:00:00",
                status=422, cost=0.0, snapshot=None,
            )
        report = self._report()
        sub = self._subs(self._checks(report)["usage_logs"])["price_snapshot_presence"]
        self.assertEqual(sub["status"], "ok")
        self.assertEqual(sub["metrics"]["missing_rows"], 2)
        self.assertEqual(sub["metrics"]["missing_success_before_snapshot_era"], 1)
        self.assertEqual(sub["metrics"]["missing_success_after_snapshot_era"], 0)
        self.assertEqual(sub["metrics"]["missing_failure_rows"], 1)

    def test_no_snapshot_in_db_all_missing_success_are_before_era(self):
        self._user(1, 0.0)
        with db.db() as conn:
            for index in range(12):
                self._insert(
                    conn, f"all-missing-{index}",
                    created_at="2026-01-09 00:00:00", snapshot=None,
                )
        report = self._report()
        sub = self._subs(self._checks(report)["usage_logs"])["price_snapshot_presence"]
        self.assertEqual(sub["status"], "ok")
        self.assertEqual(sub["metrics"]["missing_success_before_snapshot_era"], 12)
        self.assertEqual(sub["metrics"]["missing_success_after_snapshot_era"], 0)
        self.assertEqual(sub["metrics"]["missing_failure_rows"], 0)

    def test_invalid_snapshot_json_fails_even_without_after_era_missing(self):
        self._user(1, 0.0)
        with db.db() as conn:
            self._insert(
                conn, "era-anchor", created_at="2026-01-10 00:00:00",
                snapshot="{not-json",
            )
        report = self._report()
        sub = self._subs(self._checks(report)["usage_logs"])["price_snapshot_presence"]
        self.assertEqual(sub["status"], "fail")
        self.assertEqual(sub["metrics"]["invalid_json_rows"], 1)
        self.assertEqual(sub["metrics"]["missing_success_after_snapshot_era"], 0)


class ExpiredHoldGraceTests(AuditBase):
    def _seed_references_and_holds(self, *, expires_at):
        self._user(1, 0.0)
        with db.db() as conn:
            conn.execute(
                """INSERT INTO account_groups(id, name, description, visibility,
                   allowed_models, strategy, enabled, created_at, updated_at)
                   VALUES(1, 'group', '', 'public', '[]', 'smart', 1,
                          '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
            )
            conn.execute(
                """INSERT INTO gateway_keys(id, user_id, group_id, name, key_prefix,
                   key_hash, allowed_ips, allowed_models, used_od, enabled,
                   created_at, updated_at)
                   VALUES(1, 1, 1, 'key', 'sk-prefix', 'hash',
                          '[]', '[]', 0, 1,
                          '2026-01-01 00:00:00', '2026-01-01 00:00:00')"""
            )
            conn.execute(
                """INSERT INTO gateway_charge_holds(request_id, key_id, user_id,
                   group_id, amount_od, expires_at)
                   VALUES('grace-gateway', 1, 1, 1, 0.5, ?)""",
                (expires_at,),
            )
            conn.execute(
                """INSERT INTO hosting_budget_holds(request_id, aid, amount_od,
                   expires_at, est_tokens, est_images)
                   VALUES('grace-hosting', 1, 0.25, ?, 0, 0)""",
                (expires_at,),
            )

    def test_expired_holds_within_one_hour_warn_and_emit_layers(self):
        self._seed_references_and_holds(expires_at=self.now_epoch - 3600)
        report = self._report()
        holds = self._checks(report)["holds"]
        subs = self._subs(holds)
        for check_id in ("expired_gateway_holds", "expired_hosting_holds"):
            with self.subTest(check_id=check_id):
                self.assertEqual(subs[check_id]["status"], "warn")
                self.assertEqual(
                    subs[check_id]["metrics"]["expired_within_grace_count"], 1
                )
                self.assertEqual(
                    subs[check_id]["metrics"]["expired_beyond_grace_count"], 0
                )
                self.assertEqual(subs[check_id]["metrics"]["grace_seconds"], 3600)
        self.assertEqual(holds["status"], "warn")

    def test_expired_holds_beyond_one_hour_fail_and_emit_layers(self):
        self._seed_references_and_holds(expires_at=self.now_epoch - 3601)
        report = self._report()
        holds = self._checks(report)["holds"]
        subs = self._subs(holds)
        for check_id in ("expired_gateway_holds", "expired_hosting_holds"):
            with self.subTest(check_id=check_id):
                self.assertEqual(subs[check_id]["status"], "fail")
                self.assertEqual(
                    subs[check_id]["metrics"]["expired_within_grace_count"], 0
                )
                self.assertEqual(
                    subs[check_id]["metrics"]["expired_beyond_grace_count"], 1
                )
        self.assertEqual(holds["status"], "fail")


if __name__ == "__main__":
    unittest.main()
