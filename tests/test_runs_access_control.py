import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, notices, platform_db, sharing


class RunsAccessControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db"))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({
            "auth": {"registration_enabled": True, "require_email_verification": False},
        })

        password = secrets.token_urlsafe(18)
        self.admin = auth.register_user("access-admin", password)
        self.owner = auth.register_user("access-owner", password)
        self.other = auth.register_user("access-other", password)
        self.viewer = auth.register_user("access-viewer", password)
        sharing.save(dict(apps=["zcode"]), self.admin)

        # Hosted by owner and submitted by owner.
        self.owner_aid = db.create_account(
            "zcode", "owner-hosted", {}, {"uid": "owner-hosted"}, applicant=self.owner
        )
        # Belongs to another viewer, also approved so it is part of the active pool.
        self.other_aid = db.create_account(
            "zcode", "other-hosted", {}, {"uid": "other-hosted"}, applicant=self.other
        )
        # Owner submitted it for review, but it is still pending approval.
        self.pending_aid = db.create_account(
            "zcode", "owner-pending", {}, {"uid": "owner-pending"}, applicant=self.owner
        )
        # Only the redesigned hosting_accounts table attributes this account to owner.
        self.ha_only_aid = db.create_account(
            "zcode", "ha-only", {}, {"uid": "ha-only"}, applicant=self.owner
        )
        # Stopped and paused accounts belonging to other must not leak into pool status/feed.
        self.stopped_aid = db.create_account(
            "zcode", "other-stopped", {}, {"uid": "other-stopped"}, applicant=self.other
        )
        self.paused_aid = db.create_account(
            "zcode", "other-paused", {}, {"uid": "other-paused"}, applicant=self.other
        )
        with db.db() as conn:
            # A cleared pending_by alone is not evidence of approval.
            for aid in (self.owner_aid, self.other_aid, self.stopped_aid,
                        self.paused_aid, self.ha_only_aid):
                conn.execute("DELETE FROM hosting_drafts WHERE aid=?", (aid,))
                conn.execute("UPDATE hosting SET percent=100,total=100 WHERE aid=?", (aid,))
                conn.execute("UPDATE hosting_accounts SET state='pending' WHERE aid=?", (aid,))
                row = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
                sharing.apply_review_decision(conn, row, self.admin, True)
            conn.execute("UPDATE hosting SET stopped=1 WHERE aid=?", (self.stopped_aid,))
            conn.execute("UPDATE hosting SET paused=1 WHERE aid=?", (self.paused_aid,))
            conn.execute(
                "UPDATE hosting SET owner=? WHERE aid=?",
                (self.admin["id"], self.pending_aid),
            )
            conn.execute(
                "UPDATE hosting_accounts SET owner=? WHERE aid=?",
                (self.admin["id"], self.pending_aid),
            )
            conn.execute(
                "UPDATE hosting SET owner=? WHERE aid=?",
                (self.admin["id"], self.ha_only_aid),
            )

        # Pending account run inserted before owner_run so owner's newest run stays owner_run.
        self.pending_run = db.insert_run(
            self.pending_aid, "chat", "manual", "success", "OK", "pending secret message",
            {"prompt": "PENDING_PROMPT", "response": "PENDING_RESPONSE", "model": "m"}, 6,
        )
        self.owner_run = db.insert_run(
            self.owner_aid, "chat", "manual", "success", "OK", "own message",
            {"prompt": "OWN_PROMPT", "response": "OWN_RESPONSE", "model": "m"}, 12,
        )
        # Newer runs on other accounts verify limit is applied after visibility filtering.
        self.other_run = db.insert_run(
            self.other_aid, "chat", "manual", "success", "OK", "other message",
            {"prompt": "OTHER_PROMPT", "response": "OTHER_RESPONSE", "model": "m"}, 9,
        )
        self.stopped_run = db.insert_run(
            self.stopped_aid, "chat", "manual", "success", "OK", "stopped secret message",
            {"prompt": "STOPPED_PROMPT", "response": "STOPPED_RESPONSE", "model": "m"}, 7,
        )
        self.paused_run = db.insert_run(
            self.paused_aid, "chat", "manual", "success", "OK", "paused secret message",
            {"prompt": "PAUSED_PROMPT", "response": "PAUSED_RESPONSE", "model": "m"}, 8,
        )

    def client_for(self, user):
        token = auth.create_session(user["id"])
        return TestClient(main.app, headers={"authorization": "Bearer " + token})

    def test_visible_account_ids_include_hosted_and_pending(self):
        visible = main._visible_account_ids(self.owner)
        self.assertEqual(visible, {self.owner_aid, self.pending_aid, self.ha_only_aid})
        self.assertEqual(db._visible_account_ids(self.owner), visible)
        self.assertIsNone(main._visible_account_ids(self.admin))

        other_visible = main._visible_account_ids(self.other)
        self.assertEqual(other_visible, {self.other_aid, self.stopped_aid, self.paused_aid})
        self.assertEqual(main._visible_account_ids(self.viewer), set())

    def test_old_database_without_hosting_accounts_table(self):
        with db.db() as conn:
            conn.execute("DROP TABLE hosting_accounts")

        visible = main._visible_account_ids(self.owner)
        self.assertIn(self.owner_aid, visible)
        self.assertIn(self.pending_aid, visible)
        self.assertNotIn(self.ha_only_aid, visible)
        self.assertNotIn(self.other_aid, visible)

        client = self.client_for(self.owner)
        runs = client.get("/api/runs").json()["runs"]
        self.assertEqual([run["id"] for run in runs], [self.owner_run["id"], self.pending_run["id"]])
        self.assertEqual(client.get("/api/status").status_code, 200)

    def test_viewer_runs_access_and_redaction(self):
        client = self.client_for(self.owner)

        denied = client.get(f"/api/runs?account_id={self.other_aid}")
        self.assertEqual(denied.status_code, 200)
        self.assertEqual(denied.json(), {"runs": []})
        missing = client.get("/api/runs?account_id=999999")
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json(), {"runs": []})

        own = client.get(f"/api/runs?account_id={self.owner_aid}")
        self.assertEqual(own.status_code, 200)
        runs = own.json()["runs"]
        self.assertEqual([run["id"] for run in runs], [self.owner_run["id"]])
        details = runs[0]["details"]
        self.assertNotIn("prompt", details)
        self.assertNotIn("response", details)
        self.assertNotIn("OWN_PROMPT", own.text)
        self.assertNotIn("OWN_RESPONSE", own.text)

        limited = client.get("/api/runs?limit=1")
        self.assertEqual(limited.status_code, 200)
        self.assertEqual([run["id"] for run in limited.json()["runs"]], [self.owner_run["id"]])

        # Unaffiliated viewer gets empty /api/runs even though pool accounts exist.
        viewer_runs = self.client_for(self.viewer).get("/api/runs")
        self.assertEqual(viewer_runs.status_code, 200)
        self.assertEqual(viewer_runs.json(), {"runs": []})

    def test_revision_skips_history_only_when_current_and_keeps_redaction(self):
        client = self.client_for(self.viewer)
        with patch.object(db, "status_revision", return_value="active") as version:
            data = client.get("/api/status?revision=old").json()
            self.assertEqual(data["revision"], "active")
            self.assertFalse(version.call_args.args[-1])
            self.assertNotIn("OTHER_RESPONSE", str(data))
            with patch.object(db, "recent_runs", side_effect=AssertionError("history reloaded")):
                response = client.get("/api/status?revision=active")
                self.assertEqual(response.json(), {"unchanged": True})
                self.assertIn("no-store", response.headers["cache-control"])

    def test_viewer_status_matches_active_pool_and_redacts_chat_content(self):
        # A normal user who owns zero accounts still views active pool cards on /accounts,
        # so /api/status must return those active pool accounts (excluding stopped/paused/pending)
        # while redacting chat prompt/response and masking raw account names.
        client = self.client_for(self.viewer)
        active_pool = {self.owner_aid, self.other_aid, self.ha_only_aid}

        overview_ids = {row["id"] for row in client.get("/api/overview").json()["accounts"]}
        self.assertEqual(overview_ids, active_pool)

        recent = client.get("/api/status")
        self.assertEqual(recent.status_code, 200)
        payload = recent.json()
        self.assertEqual({row["id"] for row in payload["accounts"]}, active_pool)
        run_entries = [run for row in payload["accounts"] for run in row["runs"]]
        own_entry = next(run for run in run_entries if run["id"] == self.owner_run["id"])
        self.assertNotIn("response", own_entry)
        self.assertNotIn("OWN_RESPONSE", recent.text)
        self.assertNotIn("OTHER_RESPONSE", recent.text)
        self.assertNotIn("stopped secret message", recent.text)
        self.assertNotIn("paused secret message", recent.text)
        self.assertNotIn("pending secret message", recent.text)

        daily = client.get("/api/status?days=2")
        self.assertEqual(daily.status_code, 200)
        daily_payload = daily.json()
        self.assertEqual({row["id"] for row in daily_payload["accounts"]}, active_pool)
        for row in daily_payload["accounts"]:
            self.assertEqual(row["name"], f"账户 #{row['id']}")
        self.assertNotIn("owner-hosted", daily.text)
        self.assertNotIn("other-hosted", daily.text)
        self.assertNotIn("stopped secret message", daily.text)
        self.assertNotIn("paused secret message", daily.text)
        self.assertNotIn("pending secret message", daily.text)

    def test_test_feed_uses_active_pool_set_for_viewers(self):
        seen = []

        def fake_events(allowed=None):
            seen.append(allowed)

            async def empty():
                if False:
                    yield ""

            return empty()

        active_pool = {self.owner_aid, self.other_aid, self.ha_only_aid}
        viewer_client = self.client_for(self.viewer)
        with patch.object(main.test_feed, "events", side_effect=fake_events):
            res = viewer_client.get("/api/test-feed")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(seen[-1], active_pool)

            admin_client = self.client_for(self.admin)
            res = admin_client.get("/api/test-feed")
            self.assertEqual(res.status_code, 200)
            self.assertIsNone(seen[-1])

    def test_superadmin_keeps_full_access_and_content(self):
        client = self.client_for(self.admin)

        runs = client.get("/api/runs").json()["runs"]
        self.assertEqual(
            {run["account_id"] for run in runs},
            {self.owner_aid, self.other_aid, self.stopped_aid, self.paused_aid, self.pending_aid},
        )
        other_run = next(run for run in runs if run["id"] == self.other_run["id"])
        self.assertEqual(other_run["details"]["response"], "OTHER_RESPONSE")

        own = client.get(f"/api/runs?account_id={self.owner_aid}").json()["runs"]
        self.assertEqual(own[0]["details"]["prompt"], "OWN_PROMPT")

        recent = client.get("/api/status").json()
        self.assertEqual(
            {row["id"] for row in recent["accounts"]},
            {self.owner_aid, self.other_aid, self.ha_only_aid},
        )
        entry = next(
            run for row in recent["accounts"] if row["id"] == self.owner_aid
            for run in row["runs"] if run["id"] == self.owner_run["id"]
        )
        self.assertEqual(entry["response"], "OWN_RESPONSE")

        daily = client.get("/api/status?days=2").json()
        self.assertTrue(
            {self.owner_aid, self.other_aid, self.ha_only_aid}.issubset(
                {row["id"] for row in daily["accounts"]}
            )
        )


if __name__ == "__main__":
    unittest.main()
