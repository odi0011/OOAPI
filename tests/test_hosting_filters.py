import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, main, platform_db, sharing


class HostingFiltersTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db"))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({
            "auth": {"registration_enabled": True, "require_email_verification": False},
            "proxies": [{"id": "px1", "region": "美国", "port": 10809, "url": "http://127.0.0.1:10809", "enabled": True}],
            "model_icons": {},
        })

        self.password = secrets.token_urlsafe(18)
        self.admin = auth.register_user("admin-host-test", self.password)
        self.hoster = auth.register_user("hoster-user", self.password)
        self.caller = auth.register_user("caller-user", self.password)
        platform_db.adjust_user_balance(self.admin["id"], 100)
        platform_db.adjust_user_balance(self.caller["id"], 100)

        self.aid_self = db.create_account("zcode", "SelfOne", {}, {"uid": "self-1", "proxy_id": "px1"})
        self.aid_ungrouped = db.create_account("workbuddy", "DirectTwo", {}, {"uid": "direct-2"})
        self.gid = gateway_db.create_group({"name": "Alpha组", "price_factor": 1.0, "members": [{"account_id": self.aid_self}]})["id"]
        self.gid2 = gateway_db.create_group({"name": "Beta组", "price_factor": 1.5})["id"]

        sharing.save(dict(apps=["zcode"], groups=[self.gid, self.gid2], fee=10), self.admin)
        self.aid_hosted = db.create_account(
            "zcode",
            "HostedThree",
            {},
            {"uid": "hosted-3"},
            applicant=dict(self.hoster, requested=self.gid2),
        )
        with patch.object(main, "api_balance", return_value={"values":{"credits_total":100}}):
            sharing.owner_quota(self.aid_hosted,user=self.hoster)
        sharing.change(dict(ids=[self.aid_hosted], action="submit", fee=10, percent=100),self.hoster)
        sharing.change(dict(ids=[self.aid_hosted], action="approve"), self.admin)
        sharing.change(dict(ids=[self.aid_hosted], action="group",gid=self.gid2), self.admin)

        self.key_admin = gateway_db.create_gateway_key(self.admin["id"], {"group_id": self.gid, "name": "k-admin"})[0]
        self.key_caller = gateway_db.create_gateway_key(self.caller["id"], {"group_id": self.gid2, "name": "k-caller"})[0]

        gateway_db.record_usage(
            request_id="req-self-1",
            key_id=self.key_admin["id"],
            user_id=self.admin["id"],
            group_id=self.gid,
            account_id=self.aid_self,
            protocol="openai",
            model="model-a",
            prompt_tokens=100,
            completion_tokens=20,
            cost_od=1.25,
            status_code=200,
        )
        gateway_db.record_usage(
            request_id="req-self-2",
            key_id=self.key_admin["id"],
            user_id=self.admin["id"],
            group_id=self.gid,
            account_id=self.aid_self,
            protocol="openai",
            model="model-b",
            prompt_tokens=50,
            completion_tokens=0,
            cost_od=0.0,
            status_code=429,
        )

        gateway_db.reserve_charge("req-host-1", dict(self.key_caller, user_id=self.caller["id"]), 2.0, self.aid_hosted, False)
        gateway_db.record_usage(
            request_id="req-host-1",
            key_id=self.key_caller["id"],
            user_id=self.caller["id"],
            group_id=self.gid2,
            account_id=self.aid_hosted,
            protocol="openai",
            model="model-c",
            prompt_tokens=200,
            completion_tokens=50,
            cost_od=2.0,
            status_code=200,
        )

    def test_admin_manage_filters_and_sorting(self):
        token = auth.create_session(self.admin["id"])
        client = TestClient(main.app, headers={"authorization": "Bearer " + token})

        res = client.get("/api/hosting?manage=true").json()
        self.assertEqual(res["totalRows"], 3)
        self.assertEqual(len(res["facets"]["owners"]), 2)
        proxy_vals = {p["value"] for p in res["facets"]["proxies"]}
        self.assertIn("px1", proxy_vals)
        self.assertIn("__direct__", proxy_vals)

        by_owner = client.get("/api/hosting?manage=true&owner=hoster-user").json()
        self.assertEqual([a["aid"] for a in by_owner["accounts"]], [self.aid_hosted])
        self.assertAlmostEqual(by_owner["accounts"][0]["commission"], 0.2, places=6)

        by_proxy = client.get("/api/hosting?manage=true&proxy=px1").json()
        self.assertEqual([a["aid"] for a in by_proxy["accounts"]], [self.aid_self])

        by_direct = client.get("/api/hosting?manage=true&proxy=__direct__").json()
        self.assertEqual({a["aid"] for a in by_direct["accounts"]}, {self.aid_ungrouped, self.aid_hosted})

        ungrouped = client.get("/api/hosting?manage=true&group=__none__").json()
        self.assertEqual([a["aid"] for a in ungrouped["accounts"]], [self.aid_ungrouped])

        sorted_rev = client.get("/api/hosting?manage=true&sort=revenue").json()
        self.assertEqual(sorted_rev["accounts"][0]["aid"], self.aid_hosted)

        sorted_calls = client.get("/api/hosting?manage=true&sort=calls").json()
        self.assertEqual(sorted_calls["accounts"][0]["aid"], self.aid_self)

    def test_hosting_independent_usage_filters_admin_and_hoster(self):
        token_admin = auth.create_session(self.admin["id"])
        admin_client = TestClient(main.app, headers={"authorization": "Bearer " + token_admin})

        all_res = admin_client.get("/api/hosting").json()
        self.assertEqual(all_res["count"], 2)
        self.assertEqual(len(all_res["log_facets"]["models"]), 2)
        self.assertEqual(all_res["log_facets"]["statuses"], [200, 429])

        only_err = admin_client.get("/api/hosting?log_status=err").json()
        self.assertEqual(only_err["count"], 1)
        self.assertEqual(only_err["logs"][0]["model"], "model-b")

        only_model = admin_client.get("/api/hosting?log_model=model-a").json()
        self.assertEqual(only_model["count"], 1)
        self.assertAlmostEqual(only_model["total"], 1.25, places=6)

        by_q = admin_client.get("/api/hosting?log_q=model-b").json()
        self.assertEqual(by_q["count"], 1)

        token_hoster = auth.create_session(self.hoster["id"])
        hoster_client = TestClient(main.app, headers={"authorization": "Bearer " + token_hoster})

        h_all = hoster_client.get("/api/hosting").json()
        self.assertEqual(h_all["count"], 1)
        self.assertAlmostEqual(h_all["total"], 1.8, places=6)
        self.assertEqual(h_all["log_facets"]["users"][0]["username"], "caller-user")
        forbidden = {"key_id", "endpoint", "client_ip", "reasoning_effort", "price_snapshot"}
        self.assertFalse(forbidden & set(h_all["logs"][0].keys()))

        h_miss = hoster_client.get("/api/hosting?log_user=nobody").json()
        self.assertEqual(h_miss["count"], 0)
        self.assertEqual(h_miss["total"], 0)

    def _client_for(self, user):
        token = auth.create_session(user["id"])
        return TestClient(main.app, headers={"authorization": "Bearer " + token})

    def test_hosting_action_requires_ids_except_own(self):
        hoster = self._client_for(self.hoster)
        for payload in (
            {"action": "pause", "ids": []},
            {"action": "pause"},
            {"action": "resume", "ids": []},
            {"action": "withdraw", "ids": []},
            {"action": "limits", "ids": []},
        ):
            res = hoster.post("/api/hosting/action", json=payload)
            self.assertEqual(res.status_code, 422, payload)
            self.assertEqual(res.json()["detail"], "请选择托管账户")

        for payload in ({"action": "own"}, {"action": "own", "ids": [], "allowed": True}):
            res = hoster.post("/api/hosting/action", json=payload)
            self.assertEqual(res.status_code, 200, payload)
            self.assertEqual(res.json(), {"ok": True})

        # Unknown actions must still fail the superadmin check before ids validation.
        for payload in ({"action": "unknown", "ids": []}, {"action": "unknown", "ids": [self.aid_hosted]}):
            res = hoster.post("/api/hosting/action", json=payload)
            self.assertEqual(res.status_code, 403, payload)

    def test_hosting_action_nonempty_ids_normal_path(self):
        admin = self._client_for(self.admin)
        res = admin.post("/api/hosting/action", json={"action": "pause", "ids": [self.aid_hosted]})
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT stopped FROM hosting WHERE aid=?", (self.aid_hosted,)).fetchone()[0], 1)

        res = admin.post("/api/hosting/action", json={"action": "resume", "ids": [self.aid_hosted]})
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT stopped FROM hosting WHERE aid=?", (self.aid_hosted,)).fetchone()[0], 0)

        res = admin.post("/api/hosting/action", json={"action": "limits", "ids": [self.aid_hosted], "percent": 50})
        self.assertEqual(res.status_code, 200, res.text)
        with db.db() as c:
            self.assertEqual(c.execute("SELECT percent FROM hosting WHERE aid=?", (self.aid_hosted,)).fetchone()[0], 50)


if __name__ == "__main__":
    unittest.main()
