"""Scheduler wiring and safety tests for hosting pending settlement."""

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app import db, scheduler
from app.hosting import record_earn, owner_summary

NOW = datetime(2026, 1, 2, 12, 0, 0, tzinfo=db.TZ)


class HostingMatureSchedulerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        patcher = patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        with db.db() as conn:
            conn.execute(
                "INSERT INTO users(id, username, password_hash, created_at, updated_at, balance_od) "
                "VALUES(10, 'owner', '', '', '', 1.0)"
            )

    def _balance(self, user_id=10):
        with db.db() as conn:
            row = conn.execute(
                "SELECT balance_od FROM users WHERE id=?", (user_id,)
            ).fetchone()
            return None if row is None else float(row[0])

    def _add_earn(
        self,
        log_id,
        *,
        owner=10,
        income=1.0,
        state="pending",
        available_at="2026-01-02 12:00:00",
        now="2026-01-02 00:00:00",
        raw=False,
    ):
        with db.db() as conn:
            if raw:
                cur = conn.execute(
                    """INSERT INTO hosting_ledger(
                           aid, owner, usage_log_id, kind, charge_od, fee_rate,
                           fee_od, income_od, state, available_at, created_at
                       ) VALUES(1, ?, ?, 'earn', 1, 0, 0, ?, ?, ?, ?)""",
                    (owner, log_id, income, state, available_at, now),
                )
                return int(cur.lastrowid)
            return record_earn(
                conn,
                aid=1,
                owner=owner,
                usage_log_id=log_id,
                charge_od=1,
                fee_rate=0,
                fee_od=0,
                income_od=income,
                state=state,
                available_at=available_at,
                now=now,
            )

    def _rows(self):
        with db.db() as conn:
            return {
                int(row["id"]): dict(row)
                for row in conn.execute("SELECT * FROM hosting_ledger").fetchall()
            }

    def test_mature_pending_repeated_and_concurrent_credits_once(self):
        due_id = self._add_earn(701, income=4.75)
        self.assertEqual(scheduler._mature_pending(now=NOW), 1)
        self.assertEqual(scheduler._mature_pending(now=NOW), 0)
        self.assertEqual(self._rows()[due_id]["state"], "available")
        self.assertAlmostEqual(self._balance(), 5.75, places=8)

        later = datetime(2026, 1, 3, 12, 0, 0, tzinfo=db.TZ)
        concurrent_id = self._add_earn(
            702,
            income=2.0,
            available_at="2026-01-03 12:00:00",
            now="2026-01-02 00:00:00",
        )
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait()
            results.append(scheduler._mature_pending(now=later))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(results), [0, 1])
        self.assertEqual(self._rows()[concurrent_id]["state"], "available")
        self.assertAlmostEqual(self._balance(), 7.75, places=8)
        self.assertEqual(scheduler._mature_pending(now=later), 0)
        self.assertAlmostEqual(self._balance(), 7.75, places=8)

    def test_bad_rows_do_not_block_batch_and_stay_pending(self):
        first = self._add_earn(801, income=1.5)
        missing_owner = self._add_earn(802, owner=999, income=9.0)
        null_owner = self._add_earn(803, owner=None, income=5.0)
        bad_income = self._add_earn(804, income="not-a-number", raw=True)
        bad_time = self._add_earn(
            805, income=3.0, available_at="0000-invalid", raw=True
        )
        last = self._add_earn(806, income=0.5)

        with self.assertLogs("signin_panel.hosting.ledger", level="WARNING"):
            processed = scheduler._mature_pending(now=NOW)
        self.assertEqual(processed, 2)

        rows = self._rows()
        self.assertEqual(rows[first]["state"], "available")
        self.assertEqual(rows[last]["state"], "available")
        for ledger_id in (missing_owner, null_owner, bad_income, bad_time):
            self.assertEqual(rows[ledger_id]["state"], "pending")
        self.assertAlmostEqual(self._balance(), 3.0, places=8)
        # A failed row never disappears into available without a balance credit.
        with db.db() as conn:
            self.assertEqual(owner_summary(conn, 999)["available_od"], 0.0)

    def test_legacy_available_future_and_invalid_available_at_untouched(self):
        legacy = self._add_earn(
            901,
            income=9.0,
            state="available",
            available_at="2026-01-01 00:00:00",
        )
        future = self._add_earn(
            902, income=2.0, available_at="2026-01-03 00:00:00"
        )
        due = self._add_earn(903, income=1.0)
        null_time = self._add_earn(904, income=4.0, available_at=None, raw=True)
        empty_time = self._add_earn(905, income=5.0, available_at="", raw=True)
        invalid_time = self._add_earn(
            906, income=6.0, available_at="0000-99-99 99:99:99", raw=True
        )

        self.assertEqual(scheduler._mature_pending(now=NOW), 1)

        rows = self._rows()
        self.assertEqual(rows[legacy]["state"], "available")
        self.assertEqual(rows[due]["state"], "available")
        for ledger_id in (future, null_time, empty_time, invalid_time):
            self.assertEqual(rows[ledger_id]["state"], "pending")
        self.assertAlmostEqual(self._balance(), 2.0, places=8)

    def test_tick_wiring_matures_due_row_in_own_transaction(self):
        due_id = self._add_earn(1001, income=3.25)
        with patch.object(scheduler, "_run_slots") as run_slots, patch.object(
            scheduler, "_last_minute", None
        ), patch.object(scheduler, "_last_cleanup", 0.0):
            scheduler.tick(NOW)
        self.assertTrue(run_slots.called)
        self.assertEqual(self._rows()[due_id]["state"], "available")
        self.assertAlmostEqual(self._balance(), 4.25, places=8)

    def test_tick_logs_maturation_failure_without_breaking_scheduling(self):
        due_id = self._add_earn(1101, income=3.25)
        now = datetime(2026, 12, 22, 10, 2, 10, tzinfo=db.TZ)
        with patch.object(
            scheduler.hosting_ledger,
            "mature_pending",
            side_effect=RuntimeError("private detail"),
        ) as mature, patch.object(scheduler, "_run_slots") as run_slots, patch.object(
            scheduler, "_last_minute", None
        ), patch.object(scheduler, "_last_cleanup", 0.0):
            with self.assertLogs("signin_panel.scheduler", level="WARNING") as logs:
                scheduler.tick(now)
        self.assertTrue(mature.called)
        self.assertTrue(run_slots.called)
        self.assertNotIn("private detail", "\n".join(logs.output))
        self.assertEqual(self._rows()[due_id]["state"], "pending")
        self.assertAlmostEqual(self._balance(), 1.0, places=8)

    def test_start_scheduler_matures_backlog_once_on_startup(self):
        due_id = self._add_earn(
            1201, income=2.5, available_at="2026-01-01 00:00:00"
        )
        with patch.object(scheduler, "_thread", None), patch.object(
            scheduler.threading, "Thread"
        ) as thread_cls, patch.object(
            scheduler, "_mature_pending", wraps=scheduler._mature_pending
        ) as mature:
            scheduler.start_scheduler()
        self.assertEqual(mature.call_count, 1)
        thread_cls.return_value.start.assert_called_once()
        self.assertEqual(self._rows()[due_id]["state"], "available")
        self.assertAlmostEqual(self._balance(), 3.5, places=8)
        self.assertEqual(scheduler._mature_pending(now=NOW), 0)
        self.assertAlmostEqual(self._balance(), 3.5, places=8)


if __name__ == "__main__":
    unittest.main()
