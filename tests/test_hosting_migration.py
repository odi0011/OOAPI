import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.hosting.migrate import migrate_legacy
from app.hosting.schema import ACCOUNT_STATES, ensure_schema


LEGACY_SCHEMA = """
CREATE TABLE accounts (
    id INTEGER PRIMARY KEY,
    pending_by INTEGER,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE hosting (
    aid INTEGER PRIMARY KEY,
    owner INTEGER,
    shared INTEGER NOT NULL DEFAULT 1,
    requested INTEGER,
    stopped INTEGER DEFAULT 0,
    paused INTEGER DEFAULT 0,
    percent REAL DEFAULT 100,
    total REAL,
    calls INTEGER DEFAULT 0,
    tokens INTEGER DEFAULT 0,
    images INTEGER DEFAULT 0
);
CREATE TABLE hosting_drafts (
    aid INTEGER PRIMARY KEY,
    quota TEXT
);
CREATE TABLE account_groups (
    id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE account_group_members (
    group_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (group_id, account_id)
);
CREATE TABLE hosting_requests (
    rid TEXT PRIMARY KEY,
    aid INTEGER,
    uid INTEGER,
    owner INTEGER,
    shared INTEGER,
    fee REAL,
    identity TEXT,
    expires INTEGER,
    log_id INTEGER UNIQUE,
    created_at TEXT,
    charge REAL,
    commission REAL,
    income REAL,
    detail TEXT
);
"""


class HostingMigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "legacy.db"
        self.conn = sqlite3.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.executescript(LEGACY_SCHEMA)
        self._seed_legacy()

    def _seed_legacy(self):
        accounts = [
            (1, 1001, "2026-01-01 00:00:01", "2026-01-01 00:00:02"),
            (2, 1002, "2026-01-01 00:00:03", "2026-01-01 00:00:04"),
            (3, None, "2026-01-01 00:00:05", "2026-01-01 00:00:06"),
            (4, None, "2026-01-01 00:00:07", "2026-01-01 00:00:08"),
            (5, None, "2026-01-01 00:00:09", "2026-01-01 00:00:10"),
            (6, None, "2026-01-01 00:00:11", "2026-01-01 00:00:12"),
            (7, None, "2026-01-01 00:00:13", "2026-01-01 00:00:14"),
            (8, None, "2026-01-01 00:00:15", "2026-01-01 00:00:16"),
            (9, None, "2026-01-01 00:00:17", "2026-01-01 00:00:18"),
            (10, None, "2026-01-01 00:00:19", "2026-01-01 00:00:20"),
            (11, None, "2026-01-01 00:00:21", "2026-01-01 00:00:22"),
        ]
        self.conn.executemany(
            "INSERT INTO accounts(id,pending_by,created_at,updated_at) VALUES(?,?,?,?)",
            accounts,
        )
        hosting = [
            # aid, owner, shared, requested, stopped, paused, percent, total, images
            (1, 1001, 1, None, 0, 0, 0, None, 0),       # pending_by, no draft
            (2, 1002, 1, None, 0, 0, 0, None, 0),       # pending_by + draft -> draft
            (3, 1003, 1, None, 1, 0, 100, 100, 0),      # stopped -> suspended
            (4, 1004, 1, None, 0, 1, 100, 100, 0),      # paused -> paused
            (5, 1005, 1, None, 0, 0, 40, 1000, 7),      # enabled group -> active
            (6, 1006, 1, None, 0, 0, 50, 0, 0),         # enabled group, total 0 -> active, od/0
            (7, 1007, 1, None, 0, 0, 0, 500, 0),        # enabled group, percent 0 -> paused
            (8, 1008, 1, None, 0, 0, 35, 500, 0),       # ungrouped shared -> paused, percent/35
            (9, 1009, 1, None, 0, 0, 60, 600, 0),       # disabled group -> paused
            (10, 1010, 1, None, 0, 0, 70, 700, 0),      # disabled membership -> paused
            (11, 1011, 0, None, 0, 0, 100, 0, 0),       # non-shared platform account -> skipped
        ]
        self.conn.executemany(
            """INSERT INTO hosting(
                   aid,owner,shared,requested,stopped,paused,percent,total,images
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            hosting,
        )
        self.conn.execute(
            "INSERT INTO hosting_drafts(aid,quota) VALUES(2,'{}')"
        )
        self.conn.executemany(
            "INSERT INTO account_groups(id,enabled) VALUES(?,?)",
            [(1, 1), (2, 0)],
        )
        self.conn.executemany(
            "INSERT INTO account_group_members(group_id,account_id,enabled) VALUES(?,?,?)",
            [(1, 5, 1), (1, 6, 1), (1, 7, 1), (1, 10, 0), (2, 9, 1)],
        )
        requests = [
            (
                "req-settled-1", 5, 200, 1005, 1, 5.0, "{}", 0, 501,
                "2026-01-02 03:04:05", 10.0, 0.5, 9.5,
                '{"username":"alice"}',
            ),
            (
                "req-settled-2", 8, 201, 1008, 1, 12.5, "{}", 0, 502,
                "2026-01-03 04:05:06", 2.0, 0.25, 1.75,
                '{"username":"bob"}',
            ),
            (
                "req-unsettled", 5, 202, 1005, 1, 5.0, "{}", 9999999999, None,
                None, None, None, None, None,
            ),
        ]
        self.conn.executemany(
            """INSERT INTO hosting_requests(
                   rid,aid,uid,owner,shared,fee,identity,expires,log_id,
                   created_at,charge,commission,income,detail
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            requests,
        )
        self.conn.commit()

    def _account(self, aid):
        self.conn.row_factory = sqlite3.Row
        try:
            return self.conn.execute(
                "SELECT * FROM hosting_accounts WHERE aid=?", (aid,)
            ).fetchone()
        finally:
            self.conn.row_factory = None

    def test_state_mapping_and_budget_defaults(self):
        stats = migrate_legacy(self.conn)
        expected_states = {
            "draft": 1,
            "pending": 1,
            "active": 2,
            "paused": 5,
            "suspended": 1,
            "degraded": 0,
            "rejected": 0,
            "withdrawn": 0,
        }
        for state in ACCOUNT_STATES:
            self.assertEqual(stats[state], expected_states[state], state)
        self.assertEqual(stats["ledger"], 2)

        expected = {
            1: ("pending", "od", 0.0),
            2: ("draft", "od", 0.0),
            3: ("suspended", "percent", 100.0),
            4: ("paused", "percent", 100.0),
            5: ("active", "percent", 40.0),
            6: ("active", "od", 0.0),
            7: ("paused", "od", 0.0),
            8: ("paused", "percent", 35.0),
            9: ("paused", "percent", 60.0),
            10: ("paused", "percent", 70.0),
        }
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_accounts").fetchone()[0],
            len(expected),
        )
        # aid 11 is a non-shared platform account without draft/pending: it
        # must not enter hosting_accounts or contribute to state statistics.
        self.assertIsNone(self._account(11))
        for aid, (state, kind, value) in expected.items():
            row = self._account(aid)
            self.assertIsNotNone(row, aid)
            self.assertEqual(row["state"], state, aid)
            self.assertEqual(row["daily_budget_kind"], kind, aid)
            self.assertAlmostEqual(row["daily_budget_value"], value, places=8)
            self.assertEqual(row["concurrency_limit"], 3)
            self.assertEqual(row["allow_self_use"], 0)
            self.assertIsNone(row["fee_rate_snapshot"])
            self.assertIsNone(row["submitted_at"])
            self.assertIsNone(row["reviewed_by"])
            self.assertIsNone(row["review_reason"])

        aid5 = self._account(5)
        self.assertEqual(aid5["owner"], 1005)
        self.assertEqual(aid5["image_daily_limit"], 7)
        self.assertEqual(aid5["created_at"], "2026-01-01 00:00:09")
        self.assertEqual(aid5["updated_at"], "2026-01-01 00:00:10")
        self.assertEqual(self._account(4)["image_daily_limit"], 0)

    def test_ledger_history_migration(self):
        migrate_legacy(self.conn)
        rows = self.conn.execute(
            """SELECT aid,owner,usage_log_id,kind,charge_od,fee_rate,fee_od,
                      income_od,state,available_at,created_at,detail_json
               FROM hosting_ledger ORDER BY usage_log_id"""
        ).fetchall()
        self.assertEqual(len(rows), 2)
        first, second = rows
        self.assertEqual(first[:4], (5, 1005, 501, "earn"))
        self.assertAlmostEqual(first[4], 10.0, places=8)
        self.assertAlmostEqual(first[5], 5.0, places=8)
        self.assertAlmostEqual(first[6], 0.5, places=8)
        self.assertAlmostEqual(first[7], 9.5, places=8)
        self.assertEqual(first[8], "available")
        self.assertEqual(first[9], "2026-01-02 03:04:05")
        self.assertEqual(first[10], "2026-01-02 03:04:05")
        self.assertEqual(first[11], '{"username":"alice"}')

        self.assertEqual(second[:4], (8, 1008, 502, "earn"))
        self.assertAlmostEqual(second[4], 2.0, places=8)
        self.assertAlmostEqual(second[5], 12.5, places=8)
        self.assertAlmostEqual(second[6], 0.25, places=8)
        self.assertAlmostEqual(second[7], 1.75, places=8)
        self.assertEqual(second[8], "available")
        self.assertEqual(second[11], '{"username":"bob"}')

        # Unsettled requests (log_id IS NULL) are not migrated.
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM hosting_ledger WHERE usage_log_id IS NULL"
            ).fetchone()[0],
            0,
        )

    def test_migration_is_idempotent_and_does_not_overwrite(self):
        first = migrate_legacy(self.conn)
        self.assertEqual(first["ledger"], 2)
        self.conn.execute(
            "UPDATE hosting_accounts SET state='degraded' WHERE aid=5"
        )
        self.conn.commit()

        second = migrate_legacy(self.conn)
        self.assertTrue(all(second[state] == 0 for state in ACCOUNT_STATES), second)
        self.assertEqual(second["ledger"], 0)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_accounts").fetchone()[0],
            10,
        )
        self.assertIsNone(self._account(11))
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM hosting_ledger").fetchone()[0],
            2,
        )
        # Existing new-system state is preserved on rerun.
        self.assertEqual(self._account(5)["state"], "degraded")

    def test_non_shared_platform_skipped_but_draft_and_pending_migrate(self):
        self.conn.executemany(
            "INSERT INTO accounts(id,pending_by,created_at,updated_at) VALUES(?,?,?,?)",
            [
                (12, None, "2026-01-01 00:00:23", "2026-01-01 00:00:24"),
                (13, 2001, "2026-01-01 00:00:25", "2026-01-01 00:00:26"),
                (14, "  ", "2026-01-01 00:00:27", "2026-01-01 00:00:28"),
            ],
        )
        self.conn.executemany(
            """INSERT INTO hosting(
                   aid,owner,shared,requested,stopped,paused,percent,total,images
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            [
                (12, 1012, 0, None, 0, 0, 100, 100, 0),
                (13, 1013, 0, None, 0, 0, 100, 100, 0),
                (14, 1014, 0, None, 0, 0, 100, 100, 0),
            ],
        )
        self.conn.execute(
            "INSERT INTO hosting_drafts(aid,quota) VALUES(12,'{}')"
        )
        self.conn.commit()

        stats = migrate_legacy(self.conn)

        self.assertIsNone(self._account(11))
        self.assertIsNone(self._account(14))
        self.assertEqual(self._account(12)["state"], "draft")
        self.assertEqual(self._account(13)["state"], "pending")
        # Skipped platform accounts are excluded from the state totals.
        self.assertEqual(sum(stats[state] for state in ACCOUNT_STATES), 12)
        self.assertEqual(stats["draft"], 2)
        self.assertEqual(stats["pending"], 2)

    def test_ensure_schema_is_repeatable_and_enforces_constraints(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / "new.db")
            try:
                ensure_schema(conn)
                ensure_schema(conn)
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertTrue(
                    {
                        "hosting_accounts",
                        "hosting_budget_holds",
                        "hosting_daily_usage",
                        "hosting_ledger",
                        "hosting_quota_snapshots",
                        "hosting_transitions",
                    }
                    <= tables
                )
                indexes = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                self.assertIn("idx_hosting_accounts_owner", indexes)
                self.assertIn("idx_hosting_ledger_state_available", indexes)
                self.assertIn("idx_hosting_daily_usage_day", indexes)

                conn.execute(
                    "INSERT INTO hosting_accounts(aid, owner) VALUES(1, 10)"
                )
                ensure_schema(conn)
                row = conn.execute(
                    "SELECT state,daily_budget_kind,concurrency_limit,"
                    "allow_self_use,image_daily_limit FROM hosting_accounts WHERE aid=1"
                ).fetchone()
                self.assertEqual(row, ("draft", "od", 3, 0, 0))

                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO hosting_accounts(aid,state) VALUES(2,'unknown')"
                    )
                conn.execute(
                    """INSERT INTO hosting_ledger(aid,usage_log_id,kind)
                       VALUES(1,501,'earn')"""
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        """INSERT INTO hosting_ledger(aid,usage_log_id,kind)
                           VALUES(1,501,'earn')"""
                    )
                # A different kind for the same usage log is allowed.
                conn.execute(
                    """INSERT INTO hosting_ledger(aid,usage_log_id,kind)
                       VALUES(1,501,'fee')"""
                )
                conn.commit()
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
