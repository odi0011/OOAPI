"""Gateway wiring tests for the redesigned hosting path (T4).

The legacy path stays byte-for-byte compatible for accounts without a row in
``hosting_accounts``; accounts with a new-table row use state/budget/concurrency
admission and budget reserve/settle.
"""
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import db, gateway_db, main, sharing
from app.hosting import budget as hosting_budget


TZ = ZoneInfo("Asia/Shanghai")
TODAY = datetime.now(TZ).strftime("%Y-%m-%d")


class HostingGatewayWiringTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.startPatch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        gateway_db.ensure_tables()
        with db.db() as c:
            for row in (
                (1, "admin", "superadmin"),
                (2, "owner", "viewer"),
                (3, "caller", "viewer"),
            ):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,'','','')",
                    row,
                )

    def startPatch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _policy(self, fee=5):
        with db.db() as c:
            c.execute(
                "INSERT INTO hosting_policy(id,value) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                (json.dumps({"fee": fee, "limit": 0, "apps": []}),),
            )

    def _add_new_account(
        self,
        aid,
        *,
        owner=2,
        state="active",
        kind="od",
        value=100.0,
        concurrency=3,
        self_use=0,
        image_limit=0,
        legacy=None,
    ):
        with db.db() as c:
            c.execute(
                "INSERT OR IGNORE INTO accounts(id,app,name,credential,profile,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (aid, "workbuddy", f"acct-{aid}", "{}", "{}", "", ""),
            )
            c.execute(
                """INSERT INTO hosting_accounts(
                       aid, owner, state, daily_budget_kind, daily_budget_value,
                       concurrency_limit, allow_self_use, image_daily_limit
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (aid, owner, state, kind, value, concurrency, self_use, image_limit),
            )
            if legacy:
                c.execute(
                    """INSERT INTO hosting(
                           aid, owner, shared, requested, percent, total,
                           stopped, paused, calls, tokens, images
                       ) VALUES(?,?,?,?,?,?,0,0,0,0,0)""",
                    (
                        aid,
                        owner,
                        legacy.get("shared", 1),
                        None,
                        legacy.get("percent", 25),
                        legacy.get("total", 100),
                    ),
                )

    def _add_legacy_account(
        self,
        aid,
        *,
        owner=2,
        shared=1,
        percent=50,
        total=100,
        calls=0,
        tokens=0,
        images=0,
    ):
        with db.db() as c:
            c.execute(
                "INSERT OR IGNORE INTO accounts(id,app,name,credential,profile,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (aid, "workbuddy", f"acct-{aid}", "{}", "{}", "", ""),
            )
            c.execute(
                """INSERT INTO hosting(
                       aid, owner, shared, requested, percent, total,
                       stopped, paused, calls, tokens, images
                   ) VALUES(?,?,?,?,?,?,0,0,?,?,?)""",
                (aid, owner, shared, None, percent, total, calls, tokens, images),
            )

    @staticmethod
    def _members(*aids):
        return [{"account_id": aid} for aid in aids]

    @staticmethod
    def _member_ids(result):
        return [m["account_id"] for m in result]

    def _daily_usage(self, aid, *, used=0, calls=0, tokens=0, images=0):
        with db.db() as c:
            c.execute(
                """INSERT OR REPLACE INTO hosting_daily_usage(
                       aid, day, used_od, calls, tokens, images
                   ) VALUES(?,?,?,?,?,?)""",
                (aid, TODAY, used, calls, tokens, images),
            )

    # 1. State filtering for new-table accounts, including accounts that are
    #    absent from the legacy hosting table.
    def test_candidates_new_account_states(self):
        for aid, state in (
            (101, "active"),
            (102, "paused"),
            (103, "draft"),
            (104, "suspended"),
            (105, "degraded"),
        ):
            self._add_new_account(aid, state=state)
        members = self._members(101, 102, 103, 104, 105)
        self.assertEqual(self._member_ids(sharing.candidates(members, 3)), [101, 105])

    # 2. Budget exhaustion, concurrency, token budget, and image limit filters.
    def test_candidates_new_account_budget_and_concurrency(self):
        self._add_new_account(110, value=10)
        self._daily_usage(110, used=10)
        self.assertEqual(sharing.candidates(self._members(110), 3), [])

        self._add_new_account(111, value=100, concurrency=2)
        now = int(time.time())
        with db.db() as c:
            hosting_budget.reserve(c, "conc-1", 111, 1, now=now)
        self.assertEqual(self._member_ids(sharing.candidates(self._members(111), 3)), [111])
        with db.db() as c:
            hosting_budget.reserve(c, "conc-2", 111, 1, now=now)
        self.assertEqual(sharing.candidates(self._members(111), 3), [])

        self._add_new_account(112, kind="tokens", value=100)
        self._daily_usage(112, calls=1, tokens=80)
        self.assertEqual(self._member_ids(sharing.candidates(self._members(112), 3)), [112])
        with db.db() as c:
            hosting_budget.reserve(c, "tok-hold", 112, 0, est_tokens=20, now=now)
        self.assertEqual(sharing.candidates(self._members(112), 3), [])

        self._add_new_account(113, value=100, image_limit=1)
        self.assertEqual(
            self._member_ids(sharing.candidates(self._members(113), 3, image=True)), [113]
        )
        with db.db() as c:
            hosting_budget.reserve(c, "img-hold", 113, 1, est_images=1, now=now)
        self.assertEqual(sharing.candidates(self._members(113), 3, image=True), [])
        self.assertEqual(
            self._member_ids(sharing.candidates(self._members(113), 3, image=False)), [113]
        )

        # Abnormal concurrency values clamp to the documented 1..10 / 3 rules.
        self._add_new_account(114, value=100, concurrency=0)
        with db.db() as c:
            hosting_budget.reserve(c, "clamp-1", 114, 1, now=now)
        self.assertEqual(sharing.candidates(self._members(114), 3), [])
        self._add_new_account(115, value=100, concurrency=99)
        with db.db() as c:
            for index in range(9):
                hosting_budget.reserve(c, f"clamp-hi-{index}", 115, 1, now=now)
        self.assertEqual(self._member_ids(sharing.candidates(self._members(115), 3)), [115])

    # 3. Self-use switch.
    def test_candidates_new_account_self_use_switch(self):
        self._add_new_account(120, owner=2, self_use=0)
        members = self._members(120)
        self.assertEqual(sharing.candidates(members, 2), [])
        self.assertEqual(self._member_ids(sharing.candidates(members, 3)), [120])
        with db.db() as c:
            c.execute("UPDATE hosting_accounts SET allow_self_use=1 WHERE aid=120")
        self.assertEqual(self._member_ids(sharing.candidates(members, 2)), [120])

    # 4. probe never checks upstream balances for new-table accounts.
    def test_probe_new_account_returns_none_without_balance_lookup(self):
        self._add_new_account(130, legacy={"percent": 25, "total": 100})
        with patch.object(main, "api_balance", side_effect=AssertionError("upstream called")):
            self.assertIsNone(sharing.probe(130, "probe-1"))

    # 5. Concurrency 3 succeeds, the 4th request fails with 503 (no single-flight).
    def test_hold_new_account_concurrency_limit(self):
        self._add_new_account(140, value=1000, concurrency=3)
        now = int(time.time())
        with db.db() as c:
            for index in range(3):
                sharing.hold(c, f"hold-{index}", 140, 3, now, None, False, est_od=1)

        with db.db() as c:
            with self.assertRaises(gateway_db.SettlementError) as ctx:
                sharing.hold(c, "hold-3", 140, 3, now, None, False, est_od=1)
            self.assertEqual(ctx.exception.status_code, 503)
            # Even when the caller catches inside the transaction, the failed
            # request must not leave a credential row or budget hold behind.
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_requests WHERE rid='hold-3'").fetchone()
            )
            self.assertIsNone(
                c.execute(
                    "SELECT 1 FROM hosting_budget_holds WHERE request_id='hold-3'"
                ).fetchone()
            )

        with db.db() as c:
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_requests WHERE aid=140 AND log_id IS NULL"
                ).fetchone()[0],
                3,
            )
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_budget_holds WHERE aid=140"
                ).fetchone()[0],
                3,
            )

    # 6. Over-budget hold returns 503 and leaves no credential row.
    def test_hold_new_account_over_budget_leaves_no_credential(self):
        self._policy(fee=5)
        self._add_new_account(150, value=10)
        now = int(time.time())
        with db.db() as c:
            sharing.hold(c, "budget-ok", 150, 3, now, None, False, est_od=10)
            with self.assertRaises(gateway_db.SettlementError) as ctx:
                sharing.hold(c, "budget-fail", 150, 3, now, None, False, est_od=1)
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_requests WHERE rid='budget-fail'").fetchone()
            )
            self.assertIsNone(
                c.execute(
                    "SELECT 1 FROM hosting_budget_holds WHERE request_id='budget-fail'"
                ).fetchone()
            )
        with db.db() as c:
            self.assertIsNotNone(
                c.execute("SELECT 1 FROM hosting_requests WHERE rid='budget-ok'").fetchone()
            )
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_requests WHERE rid='budget-fail'").fetchone()
            )

    # 7. settle records daily usage, returns the owner split snapshot, and
    #    never credits the owner balance before the ledger matures.
    def test_settle_new_account_budget_and_split(self):
        self._policy(fee=10)
        self._add_new_account(160, value=100)
        now = int(time.time())
        with db.db() as c:
            sharing.hold(c, "settle-1", 160, 3, now, None, False, est_od=4)
        with db.db() as c:
            snap, archive = {}, {}
            split = sharing.settle(
                c, "settle-1", 160, 3, 4.0, snap, archive, now, tokens=100, images=0
            )
            self.assertAlmostEqual(split[1], 3.6, places=8)
            self.assertAlmostEqual(split[2], 0.4, places=8)
            self.assertEqual(split[0], 2)
            self.assertEqual(snap["sharing"]["rate"], 10)
            self.assertAlmostEqual(snap["sharing"]["fee"], 0.4, places=8)
            self.assertAlmostEqual(snap["sharing"]["income"], 3.6, places=8)
            self.assertEqual(snap["sharing"]["settlement_hours"], 24)
            self.assertIn("available_at", snap["sharing"])
            self.assertEqual(snap["meter"]["mode"], "shared")
            self.assertNotIn("budget_error", snap)
            usage = hosting_budget.daily_usage(c, 160)
            self.assertAlmostEqual(usage["used_od"], 4.0, places=8)
            self.assertEqual(usage["calls"], 1)
            self.assertEqual(usage["tokens"], 100)
            self.assertEqual(usage["images"], 0)
            self.assertEqual(usage["in_flight"], 0)
            balance = c.execute("SELECT balance_od FROM users WHERE id=2").fetchone()[0]
            self.assertAlmostEqual(balance, 0.0, places=8)
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_ledger WHERE aid=160"
                ).fetchone()[0],
                0,
            )

    # 8. Over-budget settle records usage, auto-pauses, and still pays the split.
    def test_settle_new_account_over_budget_auto_pauses_and_splits(self):
        self._policy(fee=10)
        self._add_new_account(161, value=5)
        now = int(time.time())
        with db.db() as c:
            sharing.hold(c, "settle-over", 161, 3, now, None, False, est_od=3)
        with db.db() as c:
            snap, archive = {}, {}
            split = sharing.settle(
                c, "settle-over", 161, 3, 8.0, snap, archive, now, tokens=10, images=0
            )
            self.assertAlmostEqual(split[1], 7.2, places=8)
            self.assertAlmostEqual(split[2], 0.8, places=8)
            self.assertEqual(snap["sharing"]["rate"], 10)
            self.assertNotIn("budget_error", snap)
            usage = hosting_budget.daily_usage(c, 161)
            self.assertAlmostEqual(usage["used_od"], 8.0, places=8)
            self.assertEqual(usage["tokens"], 10)
            state = c.execute(
                "SELECT state FROM hosting_accounts WHERE aid=161"
            ).fetchone()[0]
            self.assertEqual(state, "paused")
            transition = c.execute(
                """SELECT from_state, to_state, actor, reason
                     FROM hosting_transitions WHERE aid=161 ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            self.assertEqual(
                tuple(transition),
                ("active", "paused", "system", "daily_budget_exceeded"),
            )
            balance = c.execute("SELECT balance_od FROM users WHERE id=2").fetchone()[0]
            self.assertAlmostEqual(balance, 0.0, places=8)

    # Requirement 6 fallback: budget.settle errors are recorded, not allowed to
    # swallow the already-delivered split.
    def test_settle_budget_error_keeps_sharing_split(self):
        self._policy(fee=10)
        self._add_new_account(162, value=100)
        now = int(time.time())
        with db.db() as c:
            sharing.hold(c, "settle-err", 162, 3, now, None, False, est_od=2)
            # Keep the hold and credential, but remove the budget account so
            # budget.settle raises HostingBudgetError.
            c.execute("DELETE FROM hosting_accounts WHERE aid=162")
        with db.db() as c:
            snap, archive = {}, {}
            split = sharing.settle(
                c, "settle-err", 162, 3, 2.0, snap, archive, now, tokens=5, images=0
            )
            self.assertAlmostEqual(split[1], 1.8, places=8)
            self.assertAlmostEqual(split[2], 0.2, places=8)
            self.assertIn("budget_error", snap)
            self.assertTrue(snap["budget_error"])
            self.assertEqual(snap["sharing"]["rate"], 10)
            balance = c.execute("SELECT balance_od FROM users WHERE id=2").fetchone()[0]
            self.assertAlmostEqual(balance, 0.0, places=8)

    # 9. Legacy accounts keep their old admission, probe, single-flight and split.
    def test_legacy_account_regression(self):
        self._policy(fee=5)
        self._add_legacy_account(170, shared=1, percent=50, total=100)
        members = self._members(170)
        self.assertEqual(self._member_ids(sharing.candidates(members, 3)), [170])

        with patch.object(
            main, "api_balance", return_value={"values": {"credits_total": 1000}}
        ):
            self.assertEqual(sharing.probe(170, "legacy-probe"), (50, 100))
        with patch.object(
            main, "api_balance", return_value={"values": {"credits_total": 40}}
        ):
            with self.assertRaises(gateway_db.SettlementError) as ctx:
                sharing.probe(170, "legacy-probe-low")
            self.assertEqual(ctx.exception.status_code, 503)

        now = int(time.time())
        with db.db() as c:
            sharing.hold(c, "legacy-1", 170, 3, now, (50, 100), False, est_od=1)
        with db.db() as c:
            with self.assertRaises(gateway_db.SettlementError) as ctx:
                sharing.hold(c, "legacy-2", 170, 3, now, (50, 100), False, est_od=1)
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertIn("共享额度核算中", str(ctx.exception))
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_budget_holds WHERE aid=170"
                ).fetchone()[0],
                0,
            )

        with db.db() as c:
            snap, archive = {}, {}
            split = sharing.settle(
                c, "legacy-1", 170, 3, 10.0, snap, archive, now
            )
            self.assertAlmostEqual(split[1], 9.5, places=8)
            self.assertAlmostEqual(split[2], 0.5, places=8)
            self.assertEqual(snap["sharing"]["rate"], 5)
            self.assertAlmostEqual(snap["sharing"]["fee"], 0.5, places=8)
            self.assertAlmostEqual(snap["sharing"]["income"], 9.5, places=8)
            self.assertEqual(snap["sharing"]["settlement_hours"], 24)
            balance = c.execute("SELECT balance_od FROM users WHERE id=2").fetchone()[0]
            self.assertAlmostEqual(balance, 0.0, places=8)
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM hosting_daily_usage WHERE aid=170"
                ).fetchone()[0],
                0,
            )

    # 10. release_charge deletes budget holds and tolerates a missing table.
    def test_release_charge_clears_budget_hold(self):
        self._add_new_account(180, value=100)
        now = int(time.time())
        with db.db() as c:
            sharing.hold(c, "release-1", 180, 3, now, None, False, est_od=2)
            self.assertIsNotNone(
                c.execute(
                    "SELECT 1 FROM hosting_budget_holds WHERE request_id='release-1'"
                ).fetchone()
            )
        gateway_db.release_charge("release-1")
        with db.db() as c:
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_requests WHERE rid='release-1'").fetchone()
            )
            self.assertIsNone(
                c.execute(
                    "SELECT 1 FROM hosting_budget_holds WHERE request_id='release-1'"
                ).fetchone()
            )
        gateway_db.release_charge("release-1")
        with db.db() as c:
            c.execute("DROP TABLE hosting_budget_holds")
        gateway_db.release_charge("release-missing-table")

    # Gateway integration: reserve_charge passes amount as est_od and
    # record_usage forwards token/image usage to budget settle.
    def test_resize_holds_rollback_transfer_and_stop(self):
        self._policy(fee=5)
        with db.db() as c:
            c.execute("UPDATE users SET balance_od=100 WHERE id=3")
        group = gateway_db.create_group({"name":"resize-group","price_factor":1.0})
        key, _ = gateway_db.create_gateway_key(3, {"group_id":group["id"],"name":"resize"})
        self._add_new_account(191, value=1, concurrency=2)
        self._add_new_account(192, kind="tokens", value=100, concurrency=1)
        def reserve(rid, aid, od, tokens):
            gateway_db.reserve_charge(rid,key,od,aid,est_tokens=tokens)
        def check(aid, amount, tokens):
            with db.db() as c:
                row=c.execute("""SELECT h.aid,h.amount_od,h.est_tokens,g.amount_od,
                                h.expires_at,r.expires FROM hosting_budget_holds h
                                JOIN gateway_charge_holds g ON h.request_id=g.request_id
                                JOIN hosting_requests r ON h.request_id=r.rid WHERE r.rid='a'""").fetchone()
                self.assertEqual(tuple(row[:4]), (aid,amount,tokens,amount))
                self.assertEqual(row[4],row[5])
        reserve("a",191,0.2,10)
        reserve("a",191,0.8,40)
        with self.assertRaises(gateway_db.SettlementError):
            reserve("b",191,0.5,30)
        with self.assertRaises(gateway_db.SettlementError):
            reserve("a",191,1.1,60)
        check(191,0.8,40)
        reserve("a",192,0.4,50)
        reserve("a",192,0.6,100)
        with self.assertRaises(gateway_db.SettlementError):
            reserve("a",192,0.7,101)
        check(192,0.6,100)
        with db.db() as c:
            c.execute("UPDATE hosting_accounts SET state='withdrawn' WHERE aid=192")
        with self.assertRaises(gateway_db.SettlementError):
            reserve("a",192,0.6,100)
        check(192,0.6,100)
        gateway_db.release_charge("a")
        with db.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM hosting_budget_holds").fetchone()[0],0)

    def test_gateway_reserve_and_record_usage_forward_budget_inputs(self):
        self._policy(fee=5)
        with db.db() as c:
            c.execute("UPDATE users SET balance_od=100 WHERE id=3")
        group = gateway_db.create_group(
            {"name": "wiring-group", "price_factor": 1.0}
        )
        key, _ = gateway_db.create_gateway_key(
            3, {"group_id": group["id"], "name": "wiring-key"}
        )
        self._add_new_account(190, value=1000)

        gateway_db.reserve_charge("gw-1", key, 4.0, 190, False)
        with db.db() as c:
            hold = c.execute(
                "SELECT amount_od, est_images FROM hosting_budget_holds WHERE request_id='gw-1'"
            ).fetchone()
            self.assertAlmostEqual(hold["amount_od"], 4.0, places=8)
            self.assertEqual(hold["est_images"], 0)

        gateway_db.record_usage(
            request_id="gw-1",
            key_id=key["id"],
            user_id=3,
            group_id=group["id"],
            account_id=190,
            protocol="openai",
            model="model-a",
            prompt_tokens=10,
            completion_tokens=5,
            cost_od=4.0,
            status_code=200,
        )
        with db.db() as c:
            usage = hosting_budget.daily_usage(c, 190)
            self.assertAlmostEqual(usage["used_od"], 4.0, places=8)
            self.assertEqual(usage["calls"], 1)
            self.assertEqual(usage["tokens"], 15)
            self.assertEqual(usage["images"], 0)
            self.assertIsNotNone(
                c.execute(
                    "SELECT log_id FROM hosting_requests WHERE rid='gw-1'"
                ).fetchone()[0]
            )

        gateway_db.reserve_charge("gw-2", key, 2.0, 190, True)
        with db.db() as c:
            hold = c.execute(
                "SELECT est_images FROM hosting_budget_holds WHERE request_id='gw-2'"
            ).fetchone()
            self.assertEqual(hold["est_images"], 1)
        gateway_db.record_usage(
            request_id="gw-2",
            key_id=key["id"],
            user_id=3,
            group_id=group["id"],
            account_id=190,
            protocol="openai_images",
            model="image-model",
            prompt_tokens=0,
            completion_tokens=0,
            cost_od=2.0,
            status_code=200,
        )
        with db.db() as c:
            usage = hosting_budget.daily_usage(c, 190)
            self.assertAlmostEqual(usage["used_od"], 6.0, places=8)
            self.assertEqual(usage["calls"], 2)
            self.assertEqual(usage["tokens"], 15)
            self.assertEqual(usage["images"], 1)

    # init creates the new tables but does not migrate legacy accounts.
    def test_init_creates_new_schema_without_migrating_legacy(self):
        self._add_legacy_account(200, shared=1, percent=50, total=100)
        with db.db() as c:
            sharing.init(c)
            self.assertIsNotNone(
                c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hosting_accounts'"
                ).fetchone()
            )
            self.assertIsNone(
                c.execute("SELECT 1 FROM hosting_accounts WHERE aid=200").fetchone()
            )


if __name__ == "__main__":
    unittest.main()
