"""Overview account state/label delivery and manage status filters (T7)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db, gateway_db, notices, platform_db, sharing


class HostingStateLabelTests(unittest.TestCase):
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

    def _account(
        self,
        name,
        *,
        state=None,
        keep_draft=False,
        pending=False,
        stopped=0,
        paused=0,
        percent=100,
    ):
        aid = db.create_account(
            "workbuddy", name, {}, {"uid": f"uid-{name}"}, applicant=self.owner
        )
        with db.db() as c:
            if not keep_draft:
                c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute(
                "UPDATE accounts SET pending_by=? WHERE id=?",
                (self.owner["id"] if pending else None, aid),
            )
            c.execute(
                "UPDATE hosting SET stopped=?,paused=?,percent=? WHERE aid=?",
                (stopped, paused, percent, aid),
            )
            if state is None:
                c.execute("DELETE FROM hosting_accounts WHERE aid=?", (aid,))
            else:
                c.execute(
                    "UPDATE hosting_accounts SET state=? WHERE aid=?", (state, aid)
                )
        return aid

    def _group(self, name, aid, *, enabled=True, member_enabled=True):
        with db.db() as c:
            cur = c.execute(
                "INSERT INTO account_groups(name,enabled,created_at,updated_at) "
                "VALUES(?,?,?,?)",
                (name, int(enabled), "", ""),
            )
            c.execute(
                "INSERT INTO account_group_members(group_id,account_id,enabled) "
                "VALUES(?,?,?)",
                (cur.lastrowid, aid, int(member_enabled)),
            )
            return cur.lastrowid

    def _by_name(self, accounts):
        return {a["name"]: (a["state"], a["state_label"]) for a in accounts}

    def test_overview_uses_new_state_and_label_dictionary(self):
        draft = self._account("draft", state="draft", keep_draft=True)
        pending = self._account("pending", state="pending", pending=True)
        active_grouped = self._account("active-grouped", state="active")
        self._group("enabled-group", active_grouped)
        active_ungrouped = self._account("active-ungrouped", state="active")
        active_disabled = self._account("active-disabled", state="active")
        self._group("disabled-group", active_disabled, enabled=False)
        rejected = self._account("rejected", state="rejected", percent=0)
        withdrawn = self._account(
            "withdrawn", state="withdrawn", paused=1, percent=0
        )
        accounts = sharing.overview(user=self.owner)["accounts"]
        self.assertEqual(
            self._by_name(accounts),
            {
                "draft": ("draft", "待设置额度"),
                "pending": ("pending", "待审核"),
                "active-grouped": ("active", "已启用"),
                "active-ungrouped": ("active", "未分配"),
                "active-disabled": ("active", "未分配"),
                "rejected": ("rejected", "已驳回"),
                "withdrawn": ("withdrawn", "已撤回"),
            },
        )
        self.assertEqual(
            {a["aid"] for a in accounts},
            {draft, pending, active_grouped, active_ungrouped, active_disabled, rejected, withdrawn},
        )

    def test_overview_falls_back_to_legacy_flags_without_state_row(self):
        draft = self._account("legacy-draft", keep_draft=True, pending=True)
        pending = self._account("legacy-pending", pending=True)
        stopped = self._account("legacy-stopped", stopped=1)
        paused = self._account("legacy-paused", paused=1)
        degraded = self._account("legacy-degraded")
        active_grouped = self._account("legacy-active-grouped")
        self._group("legacy-group", active_grouped)
        active_ungrouped = self._account("legacy-active-ungrouped")
        with db.db() as c:
            for _ in range(4):
                c.execute(
                    "INSERT INTO runs(account_id,kind,trigger,status,result,message,created_at) "
                    "VALUES(?, 'chat', 'manual', 'failed', '', '', '')",
                    (degraded,),
                )
        accounts = sharing.overview(user=self.owner)["accounts"]
        self.assertEqual(
            self._by_name(accounts),
            {
                "legacy-draft": ("draft", "待设置额度"),
                "legacy-pending": ("pending", "待审核"),
                "legacy-stopped": ("suspended", "管理停用"),
                "legacy-paused": ("paused", "已暂停"),
                "legacy-degraded": ("degraded", "探测恢复中"),
                "legacy-active-grouped": ("active", "已启用"),
                "legacy-active-ungrouped": ("active", "未分配"),
            },
        )
        self.assertIn(draft, {a["aid"] for a in accounts})
        self.assertIn(pending, {a["aid"] for a in accounts})
        self.assertIn(stopped, {a["aid"] for a in accounts})
        self.assertIn(paused, {a["aid"] for a in accounts})

    def test_legacy_database_without_new_table_falls_back_safely(self):
        draft = self._account("old-draft", keep_draft=True, pending=True)
        pending = self._account("old-pending", pending=True)
        stopped = self._account("old-stopped", stopped=1)
        paused = self._account("old-paused", paused=1)
        degraded = self._account("old-degraded")
        active = self._account("old-active")
        self._group("old-group", active)
        with db.db() as c:
            for _ in range(4):
                c.execute(
                    "INSERT INTO runs(account_id,kind,trigger,status,result,message,created_at) "
                    "VALUES(?, 'chat', 'manual', 'failed', '', '', '')",
                    (degraded,),
                )
            c.execute("DROP TABLE hosting_accounts")
        accounts = sharing.overview(user=self.owner)["accounts"]
        self.assertEqual(
            self._by_name(accounts),
            {
                "old-draft": ("draft", "待设置额度"),
                "old-pending": ("pending", "待审核"),
                "old-stopped": ("suspended", "管理停用"),
                "old-paused": ("paused", "已暂停"),
                "old-degraded": ("degraded", "探测恢复中"),
                "old-active": ("active", "已启用"),
            },
        )
        self.assertTrue(all(aid for aid in (draft, pending, stopped, paused, degraded, active)))
        managed = sharing.overview(manage=True, status="管理停用", user=self.admin)
        self.assertEqual([a["aid"] for a in managed["accounts"]], [stopped])

    def test_manage_status_filter_supports_new_labels(self):
        pending = self._account("m-pending", state="pending", pending=True)
        active = self._account("m-active", state="active")
        self._group("m-group", active)
        ungrouped = self._account("m-ungrouped", state="active")
        rejected = self._account("m-rejected", state="rejected", percent=0)
        withdrawn = self._account("m-withdrawn", state="withdrawn", paused=1, percent=0)
        draft_with_row = self._account("m-draft-row", state="draft", keep_draft=True, pending=True)
        draft_without_row = self._account("m-draft", state="draft")

        def filter_ids(label):
            res = sharing.overview(manage=True, status=label, user=self.admin)
            return {a["aid"] for a in res["accounts"]}

        self.assertEqual(filter_ids("待审核"), {pending})
        self.assertEqual(filter_ids("已启用"), {active})
        self.assertEqual(filter_ids("未分配"), {ungrouped})
        self.assertEqual(filter_ids("已驳回"), {rejected})
        self.assertEqual(filter_ids("已撤回"), {withdrawn})
        self.assertEqual(filter_ids("待设置额度"), {draft_without_row})
        self.assertNotIn(draft_with_row, filter_ids("待设置额度"))

        all_items = {
            a["aid"]: (a["state"], a["state_label"])
            for a in sharing.overview(manage=True, user=self.admin)["accounts"]
        }
        self.assertNotIn(draft_with_row, all_items)
        self.assertEqual(all_items[rejected], ("rejected", "已驳回"))
        self.assertEqual(all_items[withdrawn], ("withdrawn", "已撤回"))
        self.assertEqual(all_items[draft_without_row], ("draft", "待设置额度"))

    def test_manage_status_filter_legacy_fallback_uses_legacy_labels(self):
        stopped = self._account("legacy-filter-stopped", stopped=1)
        grouped = self._account("legacy-filter-grouped")
        self._group("legacy-filter-group", grouped)
        res = sharing.overview(manage=True, status="管理停用", user=self.admin)
        self.assertEqual([a["aid"] for a in res["accounts"]], [stopped])
        self.assertEqual(res["accounts"][0]["state"], "suspended")
        self.assertEqual(res["accounts"][0]["state_label"], "管理停用")
        res = sharing.overview(manage=True, status="已启用", user=self.admin)
        self.assertEqual([a["aid"] for a in res["accounts"]], [grouped])


if __name__ == "__main__":
    unittest.main()
