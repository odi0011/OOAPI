"""Notification / announcement integrity tests."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing
from app.hosting import degraded as hosting_degraded
from app.hosting import ledger as hosting_ledger


class NoticeCenterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self._patch(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        self.admin = dict(id=1, username="admin", role="superadmin", permissions=[])
        self.owner = dict(id=2, username="owner", role="viewer", permissions=["accounts:read"])
        self.other = dict(id=3, username="other", role="viewer", permissions=["accounts:read"])
        with db.db() as c:
            for user in (self.admin, self.owner, self.other):
                c.execute(
                    "INSERT INTO users(id,username,role,password_hash,created_at,updated_at) "
                    "VALUES(?,?,?,'','','')",
                    (user["id"], user["username"], user["role"]),
                )
        self.user = self.admin
        self._patch(patch.dict(main.app.dependency_overrides, {
            auth.get_current_user: lambda: self.user,
        }))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        sharing.save(dict(apps=["workbuddy"], fee=5, limit=0), self.admin)

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _notices(self, recipient):
        with db.db() as c:
            return [
                dict(row)
                for row in c.execute(
                    "SELECT id,recipient,kind,title,body,created FROM notices "
                    "WHERE recipient=? ORDER BY id",
                    (recipient,),
                )
            ]

    def _insert_notice(self, recipient, title="测试通知", body="正文", kind="hosting"):
        with db.db() as c:
            cur = c.execute(
                "INSERT INTO notices(recipient,kind,title,body) VALUES(?,?,?,?)",
                (recipient, kind, title, body),
            )
            return int(cur.lastrowid)

    def _pending(self, name, owner_id=2):
        owner = {1: self.admin, 2: self.owner, 3: self.other}[owner_id]
        with db.db() as c:
            aid = db.create_account(
                "workbuddy", name, {"token": f"secret-token-{name}"},
                {"uid": f"uid-{name}"}, applicant=dict(owner),
            )
            c.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
            c.execute("UPDATE hosting SET percent=40,total=100 WHERE aid=?", (aid,))
            c.execute(
                "INSERT INTO hosting_accounts(aid,owner,state) VALUES(?,?,?) "
                "ON CONFLICT(aid) DO UPDATE SET owner=excluded.owner, state=excluded.state",
                (aid, owner_id, "pending"),
            )
        return aid

    def test_announcement_visible_to_new_user_with_per_user_read_state(self):
        self.user = self.admin
        res = self.client.post("/api/notices", json={"title": "系统公告", "body": "欢迎使用"})
        self.assertEqual(res.status_code, 200, res.text)
        newcomer = auth.register_user("new-user", "secret123")
        self.user = newcomer
        data = self.client.get("/api/notices").json()
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["title"], "系统公告")
        self.assertEqual(data["items"][0]["unread"], 1)
        self.assertEqual(data["unread_count"], 1)
        self.assertEqual(data["total"], 1)
        notice_id = data["items"][0]["id"]
        self.assertEqual(self.client.post(f"/api/notices/read/{notice_id}").status_code, 200)
        after = self.client.get("/api/notices").json()
        self.assertEqual(after["items"][0]["unread"], 0)
        self.assertEqual(after["unread_count"], 0)
        # Another user's read state is independent and remains unread.
        self.user = self.owner
        other_view = self.client.get("/api/notices").json()
        self.assertEqual(other_view["items"][0]["unread"], 1)
        self.assertEqual(other_view["unread_count"], 1)

    def test_mark_read_missing_and_other_users_notice_returns_404(self):
        private_id = self._insert_notice(self.owner["id"], "号主私有通知", "仅号主可见")
        self.user = self.other
        for target in (private_id, 999999):
            for suffix in ("", "?all_before=true"):
                res = self.client.post(f"/api/notices/read/{target}{suffix}")
                self.assertEqual(res.status_code, 404, res.text)
        visible = self.client.get("/api/notices").json()["items"]
        self.assertFalse(any(item["id"] == private_id for item in visible))
        with db.db() as c:
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM notice_reads WHERE user_id=? AND notice_id=?",
                    (self.other["id"], private_id),
                ).fetchone()[0],
                0,
            )
        self.user = self.owner
        self.assertEqual(self.client.post(f"/api/notices/read/{private_id}").status_code, 200)
        own = self.client.get("/api/notices").json()
        self.assertEqual(own["unread_count"], 0)

    def test_read_single_all_before_and_read_all_keep_count_consistent(self):
        first = self._insert_notice(self.owner["id"], "一")
        second = self._insert_notice(self.owner["id"], "二")
        third = self._insert_notice(self.owner["id"], "三")
        self.user = self.owner
        data = self.client.get("/api/notices").json()
        self.assertEqual(data["unread_count"], 3)
        self.assertEqual(sum(1 for item in data["items"] if item["unread"]), 3)
        self.assertEqual(self.client.post(f"/api/notices/read/{second}").status_code, 200)
        after_single = self.client.get("/api/notices").json()
        self.assertEqual(after_single["unread_count"], 2)
        self.assertEqual(sum(1 for item in after_single["items"] if item["unread"]), 2)
        self.assertEqual(self.client.post(f"/api/notices/read/{second}?all_before=true").status_code, 200)
        after_prefix = self.client.get("/api/notices").json()
        states = {item["id"]: item["unread"] for item in after_prefix["items"]}
        self.assertEqual(states[first], 0)
        self.assertEqual(states[second], 0)
        self.assertEqual(states[third], 1)
        self.assertEqual(after_prefix["unread_count"], 1)
        self.assertEqual(self.client.post("/api/notices/read-all").status_code, 200)
        after_all = self.client.get("/api/notices").json()
        self.assertEqual(after_all["unread_count"], 0)
        self.assertTrue(all(item["unread"] == 0 for item in after_all["items"]))

    def test_publish_dedup_expired_and_deleted_announcements(self):
        self.user = self.admin
        for _ in range(2):
            res = self.client.post(
                "/api/notices",
                json={"title": "维护通知", "body": "今晚维护", "dedup_key": "maint-1"},
            )
            self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM notices WHERE kind='site' AND title='维护通知'"
                ).fetchone()[0],
                1,
            )
        past = int(time.time()) - 60
        res = self.client.post(
            "/api/notices",
            json={"title": "过期公告", "body": "旧内容", "expires_at": past},
        )
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            expired_id = c.execute(
                "SELECT id FROM notices WHERE title='过期公告'"
            ).fetchone()[0]
        self.user = self.owner
        items = self.client.get("/api/notices").json()["items"]
        self.assertFalse(any(item["id"] == expired_id for item in items))
        self.assertEqual(self.client.post(f"/api/notices/read/{expired_id}").status_code, 404)
        self.user = self.admin
        self.assertEqual(
            self.client.post("/api/notices", json={"title": "待删除", "body": "内容"}).status_code,
            200,
        )
        with db.db() as c:
            live_id = c.execute("SELECT id FROM notices WHERE title='待删除'").fetchone()[0]
        self.user = self.owner
        self.assertEqual(self.client.delete(f"/api/notices/{live_id}").status_code, 403)
        self.user = self.admin
        self.assertEqual(self.client.delete(f"/api/notices/{live_id}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/notices/{live_id}").status_code, 404)
        self.user = self.other
        items = self.client.get("/api/notices").json()["items"]
        self.assertFalse(any(item["id"] == live_id for item in items))
        self.assertEqual(self.client.post(f"/api/notices/read/{live_id}").status_code, 404)

    def test_hosting_approve_and_reject_notify_owner_once_without_secrets(self):
        approved = self._pending("approve-secret")
        rejected = self._pending("reject-secret")
        self.user = self.admin
        res = self.client.post("/api/hosting/action", json={"action": "approve", "ids": [approved]})
        self.assertEqual(res.status_code, 200, res.text)
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 1)
        self.assertIn("通过", owner_notices[0]["title"] + owner_notices[0]["body"])
        self.assertIn(f"#{approved}", owner_notices[0]["body"])
        self.assertNotIn("secret-token-approve-secret", json.dumps(owner_notices, ensure_ascii=False))
        self.assertEqual(
            self.client.post("/api/hosting/action", json={"action": "approve", "ids": [approved]}).status_code,
            409,
        )
        self.assertEqual(len(self._notices(self.owner["id"])), 1)

        res = self.client.post(
            "/api/hosting/action",
            json={"action": "reject", "ids": [rejected], "reason": "资料不完整"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 2)
        self.assertIn("驳回", owner_notices[-1]["title"])
        self.assertIn("资料不完整", owner_notices[-1]["body"])
        self.assertEqual(
            self.client.post(
                "/api/hosting/action",
                json={"action": "reject", "ids": [rejected], "reason": "资料不完整"},
            ).status_code,
            409,
        )
        self.assertEqual(len(self._notices(self.owner["id"])), 2)
        self.assertEqual(self._notices(self.admin["id"]), [])

        # Legacy approve entry point shares the same owner notification.
        legacy = self._pending("legacy-approve")
        res = self.client.post(f"/api/accounts/{legacy}/approve")
        self.assertEqual(res.status_code, 200, res.text)
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 3)
        self.assertIn("通过", owner_notices[-1]["title"] + owner_notices[-1]["body"])

    def test_user_status_and_hosting_pause_resume_notifications(self):
        self.user = self.admin
        main.api_update_user(
            self.owner["id"], main.UserPatchBody(enabled=False), self.admin
        )
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 1)
        self.assertIn("停用", owner_notices[0]["title"])
        main.api_update_user(
            self.owner["id"], main.UserPatchBody(enabled=False), self.admin
        )
        self.assertEqual(len(self._notices(self.owner["id"])), 1)
        main.api_update_user(
            self.owner["id"], main.UserPatchBody(enabled=True), self.admin
        )
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 2)
        self.assertIn("恢复", owner_notices[-1]["title"])

        aid = self._pending("pause-notify")
        self.assertEqual(
            self.client.post("/api/hosting/action", json={"action": "approve", "ids": [aid]}).status_code,
            200,
        )
        before = len(self._notices(self.owner["id"]))
        self.assertEqual(
            self.client.post("/api/hosting/action", json={"action": "pause", "ids": [aid]}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/hosting/action", json={"action": "pause", "ids": [aid]}).status_code,
            200,
        )
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), before + 1)
        self.assertIn("暂停", owner_notices[-1]["title"])
        self.assertEqual(
            self.client.post("/api/hosting/action", json={"action": "resume", "ids": [aid]}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/hosting/action", json={"action": "resume", "ids": [aid]}).status_code,
            200,
        )
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), before + 2)
        self.assertIn("恢复", owner_notices[-1]["title"])

    def test_earnings_pending_mature_and_refund_notifications_are_idempotent(self):
        with db.db() as c:
            ledger_id = hosting_ledger.record_earn(
                c, aid=7, owner=self.owner["id"], usage_log_id=9001,
                charge_od=10, fee_rate=5, fee_od=0.5, income_od=9.5,
                state="pending", available_at="2026-01-03 00:00:00",
                now="2026-01-02 00:00:00",
            )
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 1)
        self.assertIn("待结算", owner_notices[0]["title"])
        self.assertIn("9.5", owner_notices[0]["body"])
        self.assertIn("#7", owner_notices[0]["body"])
        with db.db() as c:
            again = hosting_ledger.record_earn(
                c, aid=7, owner=self.owner["id"], usage_log_id=9001,
                charge_od=10, fee_rate=5, fee_od=0.5, income_od=9.5,
                state="pending", available_at="2026-01-03 00:00:00",
                now="2026-01-02 00:00:00",
            )
        self.assertEqual(again, ledger_id)
        self.assertEqual(len(self._notices(self.owner["id"])), 1)

        with db.db() as c:
            self.assertEqual(hosting_ledger.mature_pending(c, now="2026-01-03 00:00:00"), 1)
            self.assertEqual(hosting_ledger.mature_pending(c, now="2026-01-04 00:00:00"), 0)
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 2)
        self.assertIn("入账", owner_notices[-1]["title"])
        self.assertIn("9.5", owner_notices[-1]["body"])

        self.user = self.admin
        res = self.client.post(
            f"/api/hosting/ledger/{ledger_id}/refund", json={"reason": "测试冲正"}
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertFalse(res.json()["already_refunded"])
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 3)
        self.assertIn("冲正", owner_notices[-1]["title"])
        self.assertIn("测试冲正", owner_notices[-1]["body"])
        res = self.client.post(
            f"/api/hosting/ledger/{ledger_id}/refund", json={"reason": "测试冲正"}
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["already_refunded"])
        self.assertEqual(len(self._notices(self.owner["id"])), 3)

    def test_degraded_owner_notice_not_duplicated_on_repeated_evaluation(self):
        aid = self._pending("degrade-once")
        with db.db() as c:
            c.execute("UPDATE accounts SET pending_by=NULL WHERE id=?", (aid,))
            c.execute(
                "UPDATE hosting SET shared=1,owner=?,percent=100,total=100 WHERE aid=?",
                (self.owner["id"], aid),
            )
            c.execute(
                "UPDATE hosting_accounts SET owner=?,state='active' WHERE aid=?",
                (self.owner["id"], aid),
            )
        now_dt = datetime.now(db.TZ)
        with db.db() as c:
            for i in range(20):
                c.execute(
                    "INSERT INTO gateway_usage_logs(account_id,status_code,error,ttft_ms,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (
                        aid, 400, "账号被封", 100,
                        (now_dt - timedelta(minutes=5 + i)).strftime("%Y-%m-%d %H:%M:%S"),
                    ),
                )
        with db.db() as c:
            c.execute("BEGIN IMMEDIATE")
            changes = hosting_degraded.evaluate_all(c, now=now_dt)
        self.assertEqual([item["action"] for item in changes], ["degrade"])
        owner_notices = self._notices(self.owner["id"])
        self.assertEqual(len(owner_notices), 1)
        self.assertIn("降权", owner_notices[0]["title"] + owner_notices[0]["body"])
        with db.db() as c:
            c.execute("BEGIN IMMEDIATE")
            self.assertEqual(hosting_degraded.evaluate_all(c, now=now_dt), [])
        self.assertEqual(len(self._notices(self.owner["id"])), 1)


if __name__ == "__main__":
    unittest.main()
