"""Reauth-required classification and cooldown backoff tests."""
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from app import db, scheduler, service


class ReauthBackoffTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "panel.db"))
        self.enterContext(patch.dict(os.environ, {
            "ODAI_OPENAI_KEY_ENABLED": "1",
            "ODAI_OPENAI_CREDENTIAL_KEY": Fernet.generate_key().decode("ascii"),
        }))
        self.enterContext(patch.object(service, "_pace_app"))
        db.init_db()
        credential = {
            "auth_mode": "chatgpt_oauth",
            "access_token": "at_fixture",
            "refresh_token": "rt_fixture",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) + 7200,
        }
        self.aid = db.create_account(
            db.OPENAI_APP,
            "reauth-fixture",
            credential,
            {"official_auth_mode": "chatgpt_oauth"},
        )

    def failure(self, *, code="subscription_reauth_required", upstream="token_revoked",
                message="ChatGPT 订阅授权已失效，且账户未配置完整的自动登录凭据", details=None):
        payload = {
            "status_code": 401,
            "code": code,
            "upstream_code": upstream,
        }
        if details is not None:
            payload = details
        outcome = {
            "status": "failed",
            "result": "ERROR",
            "message": message,
            "details": payload,
        }
        return patch.object(service, "_run_with_risk", return_value=(outcome, 1, []))

    def success(self, *, status="success", result="OK"):
        outcome = {
            "status": status,
            "result": result,
            "message": "ok",
            "details": {"metrics": {"requests": 1}},
        }
        return patch.object(service, "_run_with_risk", return_value=(outcome, 1, []))

    def fail_once(self, trigger="manual", **kwargs):
        with self.failure(**kwargs):
            return service.run_account_job(self.aid, "test", trigger)

    def test_reauth_result_backoff_and_first_warning(self):
        with self.assertLogs("signin_panel.service", level="WARNING") as captured:
            run = self.fail_once("schedule")
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["result"], "REAUTH_REQUIRED")
        self.assertNotEqual(run["result"], "ERROR")
        self.assertEqual(run["details"]["code"], "subscription_reauth_required")
        self.assertEqual(run["details"]["upstream_code"], "token_revoked")
        self.assertEqual(run["details"]["reauth_reason_code"], "token_revoked")
        cooldown = db.get_cooldown(self.aid)
        self.assertIsNotNone(cooldown)
        self.assertTrue(db.is_reauth_cooldown(cooldown))
        self.assertTrue(db.reauth_backoff_active(self.aid))
        self.assertAlmostEqual(cooldown["until_ts"] - time.time(), 6 * 3600, delta=5)
        output = "\n".join(captured.output)
        self.assertIn(str(self.aid), output)
        self.assertIn("21600", output)
        self.assertTrue(any("WARNING" in line for line in captured.output))

    def test_subscription_invalid_without_auto_login_is_reauth_required(self):
        run = self.fail_once(
            "manual",
            code="",
            upstream="",
            message="ChatGPT 订阅授权已失效，请补充登录邮箱、密码与 TOTP 或重新授权",
            details={"status_code": 401},
        )
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["result"], "REAUTH_REQUIRED")
        self.assertEqual(run["details"]["status_code"], 401)
        self.assertEqual(run["details"]["reauth_reason_code"], "official_reauth_required")

    def test_schedule_skips_backoff_without_run_or_log(self):
        self.fail_once("manual")
        before = len(db.list_runs(self.aid, 50))
        db.save_settings({
            "test_enabled": True,
            "checkin_enabled": False,
            "test_times": ["10:00"],
            "test_rule": {
                "mode": "daily", "start": "00:00", "interval": 60,
                "weekdays": [1, 2, 3, 4, 5, 6, 7], "test_type": "status",
            },
        })
        settings = db.load_settings()
        now = datetime(2026, 12, 27, 10, 0, tzinfo=db.TZ)
        with patch.object(scheduler.service, "run_accounts_async") as run_async, \
             patch.object(scheduler.log, "info") as scheduler_info:
            scheduler._run_slots(settings, now)
        run_async.assert_not_called()
        scheduler_info.assert_not_called()
        self.assertEqual(len(db.list_runs(self.aid, 50)), before)

        with patch.object(service, "_run_with_risk") as risk, \
             patch.object(service.log, "info") as service_info, \
             patch.object(service.log, "warning") as service_warning:
            result = service.run_account_job(self.aid, "test", "schedule")
        self.assertIsNone(result)
        risk.assert_not_called()
        service_info.assert_not_called()
        service_warning.assert_not_called()
        self.assertEqual(len(db.list_runs(self.aid, 50)), before)

    def test_manual_run_bypasses_backoff_and_updates_it(self):
        self.fail_once("manual")
        first = db.get_cooldown(self.aid)
        self.assertAlmostEqual(first["until_ts"] - time.time(), 6 * 3600, delta=5)
        with patch.object(service.log, "warning") as warning:
            with self.failure():
                run = service.run_account_job(self.aid, "test", "manual")
        warning.assert_not_called()
        self.assertIsNotNone(run)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["result"], "REAUTH_REQUIRED")
        self.assertEqual(run["details"]["reauth_failures"], 2)
        second = db.get_cooldown(self.aid)
        self.assertAlmostEqual(second["until_ts"] - time.time(), 12 * 3600, delta=5)
        self.assertEqual(run["details"]["cooldown_until"], second["until_ts"])

    def test_success_and_reauth_clear_backoff(self):
        self.fail_once("manual")
        self.assertTrue(db.reauth_backoff_active(self.aid))
        with self.success():
            run = service.run_account_job(self.aid, "test", "manual")
        self.assertEqual(run["status"], "success")
        self.assertIsNone(db.get_cooldown(self.aid))

        self.fail_once("manual")
        self.assertTrue(db.reauth_backoff_active(self.aid))
        db.set_official_reauth_state(self.aid, False)
        self.assertIsNone(db.get_cooldown(self.aid))

    def test_exponential_backoff_caps_at_72_hours(self):
        expected_hours = [6, 12, 24, 48, 72, 72]
        for index, hours in enumerate(expected_hours, start=1):
            with self.failure():
                run = service.run_account_job(self.aid, "test", "manual")
            self.assertEqual(run["details"]["reauth_failures"], index)
            self.assertEqual(run["details"]["reauth_backoff_sec"], hours * 3600)
            cooldown = db.get_cooldown(self.aid)
            self.assertAlmostEqual(cooldown["until_ts"] - time.time(), hours * 3600, delta=5)

    def test_ordinary_error_is_unchanged(self):
        outcome = {
            "status": "failed",
            "result": "ERROR",
            "message": "上游返回 HTTP 500",
            "details": {"http": 500, "code": "upstream_error"},
        }
        with patch.object(service, "_run_with_risk", return_value=(outcome, 1, [])), \
             patch.object(service.log, "warning") as warning:
            run = service.run_account_job(self.aid, "test", "schedule")
        warning.assert_not_called()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["result"], "ERROR")
        self.assertIsNone(db.get_cooldown(self.aid))
        self.assertNotIn("reauth_reason_code", run["details"])


if __name__ == "__main__":
    unittest.main()
