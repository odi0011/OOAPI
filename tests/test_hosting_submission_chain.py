"""End-to-end data-layer tests for new hosting submissions (phase-one chain).

Covers admission creating the redesigned draft row, submission moving it to
pending with review/budget metadata, approval/rejection syncing, data-layer
resubmission after rejection or withdraw, legacy-database fallback, and
idempotent migration alongside new accounts.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db, gateway_db, notices, platform_db, sharing
from app.hosting import state as hosting_state
from app.hosting.migrate import migrate_legacy
from app.hosting.schema import ACCOUNT_STATES


class HostingSubmissionChainTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = dict(id=1, username="admin", role="superadmin")
        self.owner = dict(id=2, username="owner", role="viewer", permissions=["accounts:read"])
        with db.db() as c:
            for user in (self.admin, self.owner):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(:id,:username,:role,'','','')",
                    user,
                )
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _draft(self, name="submission"):
        return db.create_account(
            "workbuddy", name, {}, {"uid": f"uid-{name}"}, applicant=self.owner
        )

    def _quota(self, aid, amount=100):
        quota = {"kind": "amount", "amount": amount, "unit": "积分", "ts": time.time()}
        with db.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO hosting_drafts(aid, quota) VALUES(?, ?)",
                (aid, json.dumps(quota)),
            )

    def _submit(self, aid, percent=40, amount=100):
        self._quota(aid, amount)
        sharing.change(
            dict(ids=[aid], action="submit", fee=5, percent=percent), self.owner
        )

    def _row(self, aid):
        with db.db() as c:
            return c.execute(
                "SELECT * FROM hosting_accounts WHERE aid=?", (aid,)
            ).fetchone()

    def _transitions(self, aid):
        with db.db() as c:
            return [
                tuple(row)
                for row in c.execute(
                    """SELECT from_state,to_state,actor,reason
                         FROM hosting_transitions WHERE aid=? ORDER BY id""",
                    (aid,),
                )
            ]

    def test_admit_creates_draft_row_and_platform_account_does_not(self):
        aid = self._draft("admit")
        row = self._row(aid)
        self.assertIsNotNone(row)
        self.assertEqual(row["owner"], self.owner["id"])
        self.assertEqual(row["state"], "draft")
        self.assertEqual(row["daily_budget_kind"], "od")
        self.assertEqual(row["daily_budget_value"], 0)
        self.assertEqual(row["concurrency_limit"], 3)
        self.assertEqual(row["allow_self_use"], 0)
        self.assertEqual(row["image_daily_limit"], 0)
        self.assertTrue(row["created_at"])
        self.assertEqual(row["created_at"], row["updated_at"])
        self.assertIsNone(row["submitted_at"])
        self.assertIsNone(row["review_reason"])
        with db.db() as c:
            self.assertIsNotNone(
                c.execute(
                    "SELECT 1 FROM hosting_drafts WHERE aid=?", (aid,)
                ).fetchone()
            )
            self.assertEqual(
                c.execute(
                    "SELECT owner FROM hosting WHERE aid=?", (aid,)
                ).fetchone()[0],
                self.owner["id"],
            )

        platform = db.create_account(
            "workbuddy", "platform-account", {}, {"uid": "platform-uid"}
        )
        self.assertIsNone(self._row(platform))
        with db.db() as c:
            self.assertEqual(
                c.execute(
                    "SELECT shared FROM hosting WHERE aid=?", (platform,)
                ).fetchone()[0],
                0,
            )

    def test_submit_sets_pending_fields_and_approve_activates(self):
        aid = self._draft("submit-approve")
        self._submit(aid, percent=40, amount=100)
        row = self._row(aid)
        self.assertEqual(row["owner"], self.owner["id"])
        self.assertEqual(row["state"], "pending")
        self.assertTrue(row["submitted_at"])
        self.assertIsNone(row["review_reason"])
        self.assertEqual(row["daily_budget_kind"], "percent")
        self.assertEqual(row["daily_budget_value"], 40)
        self.assertTrue(row["updated_at"])
        self.assertEqual(
            self._transitions(aid),
            [("draft", "pending", str(self.owner["id"]), None)],
        )

        sharing.change(dict(ids=[aid], action="approve"), self.admin)
        row = self._row(aid)
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["reviewed_by"], self.admin["id"])
        self.assertIsNone(row["review_reason"])
        self.assertEqual(
            self._transitions(aid)[-1],
            ("pending", "active", str(self.admin["id"]), None),
        )

    def test_reject_sets_rejected_reason_and_notifies_owner(self):
        aid = self._draft("reject")
        self._submit(aid, percent=40, amount=100)
        sharing.change(
            dict(ids=[aid], action="reject", reason="资料不完整"), self.admin
        )
        row = self._row(aid)
        self.assertEqual(row["state"], "rejected")
        self.assertEqual(row["review_reason"], "资料不完整")
        self.assertEqual(row["reviewed_by"], self.admin["id"])
        self.assertEqual(
            self._transitions(aid)[-1],
            ("pending", "rejected", str(self.admin["id"]), "资料不完整"),
        )
        with db.db() as c:
            self.assertIsNone(
                c.execute("SELECT pending_by FROM accounts WHERE id=?", (aid,)).fetchone()[0]
            )
            notice = c.execute(
                "SELECT title,body FROM notices WHERE recipient=? AND kind='hosting' "
                "ORDER BY id DESC LIMIT 1",
                (self.owner["id"],),
            ).fetchone()
        self.assertIsNotNone(notice)
        self.assertIn("驳回", notice["title"])
        self.assertIn("资料不完整", notice["body"])

    def test_rejected_account_can_be_resubmitted_at_data_layer(self):
        aid = self._draft("reject-resubmit")
        self._submit(aid, percent=40, amount=100)
        sharing.change(
            dict(ids=[aid], action="reject", reason="材料过期"), self.admin
        )
        self.assertEqual(self._row(aid)["state"], "rejected")
        with db.db() as c:
            self.assertIsNone(
                c.execute("SELECT pending_by FROM accounts WHERE id=?", (aid,)).fetchone()[0]
            )
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_drafts WHERE aid=?", (aid,)).fetchone()
            )
            # The legacy resubmission route is absent; restore the draft
            # prerequisites directly to prove the new state chain accepts it.
            c.execute(
                "UPDATE accounts SET pending_by=? WHERE id=?",
                (self.owner["id"], aid),
            )
        self._submit(aid, percent=50, amount=200)
        row = self._row(aid)
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["daily_budget_kind"], "percent")
        self.assertEqual(row["daily_budget_value"], 50)
        self.assertTrue(row["submitted_at"])
        self.assertIsNone(row["review_reason"])
        self.assertEqual(
            self._transitions(aid),
            [
                ("draft", "pending", str(self.owner["id"]), None),
                ("pending", "rejected", str(self.admin["id"]), "材料过期"),
                ("rejected", "draft", str(self.owner["id"]), None),
                ("draft", "pending", str(self.owner["id"]), None),
            ],
        )

    def test_withdrawn_account_can_be_resubmitted_at_data_layer(self):
        aid = self._draft("withdraw-resubmit")
        sharing.change(dict(ids=[aid], action="withdraw"), self.owner)
        self.assertEqual(self._row(aid)["state"], "withdrawn")
        with db.db() as c:
            self.assertIsNone(
                c.execute("SELECT pending_by FROM accounts WHERE id=?", (aid,)).fetchone()[0]
            )
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_drafts WHERE aid=?", (aid,)).fetchone()
            )
            c.execute(
                "UPDATE accounts SET pending_by=? WHERE id=?",
                (self.owner["id"], aid),
            )
        self._submit(aid, percent=30, amount=100)
        self.assertEqual(self._row(aid)["state"], "pending")
        self.assertEqual(
            self._transitions(aid),
            [
                ("draft", "withdrawn", str(self.owner["id"]), None),
                ("withdrawn", "draft", str(self.owner["id"]), None),
                ("draft", "pending", str(self.owner["id"]), None),
            ],
        )

    def test_resubmit_while_already_pending_does_not_repeat_transition(self):
        aid = self._draft("pending-noop")
        self._submit(aid, percent=40, amount=100)
        self._submit(aid, percent=60, amount=200)
        row = self._row(aid)
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["daily_budget_value"], 60)
        self.assertEqual(
            self._transitions(aid),
            [("draft", "pending", str(self.owner["id"]), None)],
        )

    def test_submission_sync_failure_rolls_back_and_is_logged(self):
        aid = self._draft("sync-failure")
        self._quota(aid, 100)
        with patch.object(
            hosting_state, "transition", side_effect=RuntimeError("boom")
        ), self.assertLogs("app.sharing", level="WARNING") as logs, self.assertRaises(sharing.HTTPException) as raised:
            sharing.change(
                dict(ids=[aid], action="submit", fee=5, percent=40), self.owner
            )
        self.assertTrue(any("hosting" in line for line in logs.output))
        self.assertEqual(raised.exception.status_code, 409)
        row = self._row(aid)
        self.assertEqual(row["state"], "draft")
        self.assertIsNone(row["submitted_at"])
        with db.db() as c:
            self.assertIsNotNone(
                c.execute("SELECT 1 FROM hosting_drafts WHERE aid=?", (aid,)).fetchone()
            )
            self.assertEqual(
                c.execute("SELECT percent FROM hosting WHERE aid=?", (aid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM notices WHERE kind='hosting' AND recipient=?",
                    (self.admin["id"],),
                ).fetchone()[0],
                0,
            )

    def test_old_database_without_new_table_admit_and_submit_succeed(self):
        with db.db() as c:
            c.execute("DROP TABLE hosting_accounts")
        with self.assertLogs("app.sharing", level="WARNING") as logs:
            aid = db.create_account(
                "workbuddy", "legacy-schema", {}, {"uid": "legacy-schema"},
                applicant=self.owner,
            )
        self.assertTrue(any("hosting account create skipped" in line for line in logs.output))
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT owner FROM hosting WHERE aid=?", (aid,)).fetchone()[0],
                self.owner["id"],
            )
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_drafts WHERE aid=?", (aid,)
                ).fetchone()[0],
                1,
            )
        self._quota(aid, 100)
        with self.assertLogs("app.sharing", level="WARNING") as logs:
            sharing.change(
                dict(ids=[aid], action="submit", fee=5, percent=40), self.owner
            )
        self.assertTrue(
            any("hosting submission sync skipped" in line for line in logs.output)
        )
        with db.db() as c:
            self.assertEqual(
                c.execute("SELECT percent FROM hosting WHERE aid=?", (aid,)).fetchone()[0],
                40,
            )
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_drafts WHERE aid=?", (aid,)).fetchone()
            )

    def test_migration_keeps_new_account_and_admit_after_migration_works(self):
        first = self._draft("migrated-existing")
        self._submit(first, percent=40, amount=100)
        sharing.change(dict(ids=[first], action="approve"), self.admin)
        with db.db() as c:
            stats = migrate_legacy(c)
        self.assertTrue(all(stats[state] == 0 for state in ACCOUNT_STATES), stats)
        self.assertEqual(stats["ledger"], 0)
        row = self._row(first)
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["owner"], self.owner["id"])
        self.assertEqual(row["daily_budget_kind"], "percent")
        self.assertEqual(row["daily_budget_value"], 40)

        second = self._draft("after-migration")
        self.assertEqual(self._row(second)["state"], "draft")
        with db.db() as c:
            stats = migrate_legacy(c)
            count = c.execute(
                "SELECT count(*) FROM hosting_accounts WHERE aid IN (?, ?)",
                (first, second),
            ).fetchone()[0]
        self.assertTrue(all(stats[state] == 0 for state in ACCOUNT_STATES), stats)
        self.assertEqual(count, 2)
        self.assertEqual(self._row(first)["state"], "active")
        self.assertEqual(self._row(second)["state"], "draft")


if __name__ == "__main__":
    unittest.main()
