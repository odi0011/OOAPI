"""Regression tests using a fresh SQLite database, with no scheduler or external requests."""

import asyncio
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_api, gateway_db, gateway_protocols, main, platform_db, pricing, providers


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / 'panel.db'))
        self.enterContext(patch.object(main, '_balance_cache', {}))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({'auth': {'registration_enabled': True, 'require_email_verification': False}})
        self.password = secrets.token_urlsafe(18)
        self.admin = auth.register_user('console-admin', self.password)
        self.uid = auth.register_user('console-user', self.password)['id']
        self.aid = db.create_account('zcode', 'demo', {}, {})
        self.gid = gateway_db.create_group({'name': 'test', 'members': [{'account_id': self.aid}]})['id']

    def test_platform_owner_history(self):
        from app import sharing
        platform_db.adjust_user_balance(self.uid,3)
        self.charge(self.key(),1)
        report=sharing.overview(user=self.admin)
        self.assertEqual([a["aid"] for a in report["accounts"]],[self.aid])
        self.assertEqual(report["accounts"][0]["groups"],["test"])
        self.assertEqual(report["total"],1)
        self.assertEqual(report["logs"][0]["account_name"],"demo")
        db.delete_account(self.aid)
        self.assertEqual(sharing.overview(user=self.admin)["count"],1)
        self.assertFalse(sharing.overview(user={"id":self.uid,"role":"viewer"})["logs"])

    def test_operator_batch(self):
        from app import sharing
        b=db.create_account("zcode","more",{}, {})
        g=gateway_db.create_group({"name":"other","members":[]})["id"]
        def change(kind,mode,**extra):
            return sharing.batch(dict(ids=[self.aid,b],kind=kind,mode=mode,**extra),self.admin)
        with self.assertRaises(main.HTTPException):
            sharing.batch(dict(ids=[b],kind="test",mode="disable"),dict(role="viewer"))
        change("groups","add",groups=[g])
        self.assertEqual(len(gateway_db.get_group(g)["members"]),2)
        change("groups","replace",groups=[self.gid])
        self.assertEqual(len(gateway_db.get_group(g)["members"]),0)
        change("groups","remove",groups=[self.gid])
        self.assertFalse(gateway_db.get_group(self.gid)["members"])
        change("test","custom",rule={"mode":"interval","interval":21,"enabled":True,"times":[]})
        change("checkin","disable")
        change("test","disable")
        change("test","enable")
        self.assertEqual(db.get_account(b)["rules"]["test"]["interval"],21)
        self.assertFalse(db.get_account(b)["enabled_checkin"])
        self.assertEqual(change("image","enable")["updated"],0)
        change("test","inherit")
        self.assertNotIn("test",db.get_account(b)["rules"])
        with patch.object(db,"load_settings",return_value={"proxies":[dict(id="node",region="test",url="http://localhost:1234")]}):
            change("proxy",None,proxy="node")
            with self.assertRaises(main.HTTPException):
                sharing.batch(dict(ids=[b,999999],kind="proxy",proxy="node"),self.admin)
        self.assertEqual(db.get_account_secret(b)["profile"]["proxy_id"],"node")

    def test_hosting(self):
        from app import sharing as sh
        owner=auth.register_user("other-owner",self.password)
        sh.save(dict(apps=["zcode"],groups=[self.gid],fee=5),self.admin)
        a,b=[db.create_account("zcode",n,{},{"uid":n},applicant=dict(owner,requested=self.gid)) for n in ("first","second")]
        with self.assertRaises(main.HTTPException):
            db.create_account("zcode","dup",{},{"uid":"first"})
        with patch.object(main,"api_balance",return_value={"values":{"credits_total":100}}):
            for aid in (a,b):
                sh.owner_quota(aid,user=owner)
                sh.change(dict(action="submit",ids=[aid],percent=100,fee=5),owner)
        sh.change(dict(ids=[a,b],action="approve"),self.admin)
        sh.change(dict(ids=[a,b],action="group",gid=self.gid),self.admin)
        self.assertFalse(sh.candidates([dict(account_id=a)],owner["id"]))
        platform_db.adjust_user_balance(self.uid,5)
        k=self.key()
        gateway_db.reserve_charge("req",dict(k,user_id=self.uid),1,a)
        for _ in range(2):
            gateway_db.record_usage(request_id="req",key_id=k["id"],user_id=self.uid,group_id=self.gid,account_id=a,protocol="openai",model="example",prompt_tokens=1,completion_tokens=2,cost_od=1)
        sh.change(dict(ids=[a],action="withdraw"),owner)
        report=sh.overview(user=owner)
        self.assertEqual(report["total"],.95)
        self.assertEqual(report["logs"][0]["commission"],.05)
        self.assertEqual(len(report["accounts"]),2)
        withdrawn=next(x for x in report["accounts"] if x["aid"]==a)
        self.assertEqual(withdrawn["paused"],1)
        self.assertEqual(withdrawn["percent"],0)
        self.assertIsNone(withdrawn["pending_by"])
        self.assertFalse(sh.below_limit({"percent":40,"total":100},{"balance":60}))

    def test_hosting_access_and_limits(self):
        from app import sharing as sh
        viewer=auth.register_user("owner-user",self.password)
        uid=viewer["id"]
        client=TestClient(main.app,headers={"authorization":"Bearer "+auth.create_session(uid)})
        self.assertEqual(client.get("/api/hosting?manage=true").status_code,403)
        self.assertEqual(client.put("/api/hosting/policy",json={}).status_code,403)
        self.assertEqual(client.post("/api/hosting/action",json={"action":"withdraw","ids":[self.aid]}).status_code,403)
        sh.save(dict(apps=["zcode"],limit=1),self.admin)
        aid=db.create_account("zcode","mine",{},{"uid":"mine"},applicant=dict(viewer,percent=50,total=100))
        with self.assertRaises(main.HTTPException):
            db.create_account("zcode","more",{},{"uid":"more"},applicant=viewer)
        with patch.object(main,"api_balance",return_value={"values":{"balance":100}}):
            self.assertEqual(client.post(f"/api/hosting/{aid}/quota").status_code,200)
        sh.change(dict(action="submit",ids=[aid],percent=50,fee=5),viewer)
        sh.change(dict(action="approve",ids=[aid]),self.admin)
        sh.change(dict(action="group",ids=[aid],gid=self.gid),self.admin)
        self.assertEqual(client.post("/api/hosting/action",json={"action":"own","allowed":True}).status_code,200)
        self.assertTrue(sh.candidates([dict(account_id=aid)],uid))
        with patch.object(main,"api_balance") as balance:
            self.assertIsNone(sh.probe(aid,"r"))
            balance.assert_not_called()
        platform_db.adjust_user_balance(uid,2)
        k=gateway_db.create_gateway_key(uid,{"group_id":self.gid,"name":"private"})[0]
        with patch.object(main,"api_balance",return_value={"values":{"windows":[{"remaining":70}]}}):
            gateway_db.reserve_charge("self",dict(k,user_id=uid),1,aid,True)
        gateway_db.record_usage(request_id="self",key_id=k["id"],user_id=uid,group_id=self.gid,account_id=aid,
            protocol="openai_images",model="image",prompt_tokens=0,completion_tokens=0,cost_od=1)
        data=client.get("/api/hosting").json()
        self.assertEqual(data["total"],.95)
        self.assertFalse({"key_id","endpoint","client_ip","reasoning_effort","price_snapshot"} & data["logs"][0].keys())
        self.assertEqual(gateway_db.list_usage_logs(user_id=uid,is_superadmin=False)[0]["owner"]["username"],"owner-user")
        with db.db() as c:
            # Self-use income is pending for the default 24h settlement window.
            self.assertEqual(c.execute("SELECT balance_od FROM users WHERE id=?",(uid,)).fetchone()[0],1.0)
            ledger = c.execute(
                "SELECT income_od, state, available_at FROM hosting_ledger WHERE owner=?", (uid,)
            ).fetchone()
            self.assertIsNotNone(ledger)
            self.assertEqual(ledger["state"], "pending")
            self.assertAlmostEqual(ledger["income_od"], 0.95, places=8)
            from app.hosting import mature_pending
            self.assertEqual(mature_pending(c, now=ledger["available_at"]), 1)
            self.assertEqual(c.execute("SELECT balance_od FROM users WHERE id=?",(uid,)).fetchone()[0],1.95)
            c.execute("UPDATE users SET enabled=0 WHERE id=?",(uid,))
        self.assertFalse(sh.candidates([dict(account_id=aid)],self.uid))

    def key(self, **limits):
        return gateway_db.create_gateway_key(self.uid, {'group_id': self.gid, 'name': 'demo', **limits})[0]

    def charge(self, key, price):
        return gateway_db.record_usage(key_id=key['id'], user_id=self.uid, group_id=self.gid,
                                       account_id=self.aid, protocol='openai', model='example',
                                       prompt_tokens=3, completion_tokens=5, cost_od=price)

    def test_group_rail_cold_catalog(self):
        from app import chat
        import time
        with patch.object(chat, "_models_cache", {}), patch.object(main, "_card_retry", {}), patch.object(main.threading,"Thread"):
            self.assertTrue(main.group_cards(self.admin)["cards"][self.gid]["loading"])
            main._card_retry[self.aid]=time.monotonic()+60
            self.assertTrue(main.group_cards(self.admin)["cards"][self.gid]["failed"])
            chat._models_cache[self.aid]=(time.time(),[{"id":"example"}])
            card=main.group_cards(self.admin)["cards"][self.gid]
            self.assertFalse(card.get("loading"))
            self.assertEqual(card["models"],{"example":"zcode"})

    def test_group_rail(self):
        from app import activity
        key=self.key()
        gateway_db.update_group(self.gid, {"allowed_models":["example"],"members":[{"account_id":self.aid,"model_routes":{"example":"real","other":"other"}}]})
        platform_db.adjust_user_balance(self.uid,1)
        self.charge(key,.01)
        cards=main.group_cards(self.admin)["cards"]
        self.assertEqual(cards[self.gid]["models"],{"example":"zcode"})
        self.assertEqual(cards[self.gid]["usage"]["input"],3)
        with patch.object(activity,"_active",{}):
            ctx={"user_id":self.uid,"group_id":self.gid}
            gid=f"g:{self.gid}"
            for aid in (1,2):
                activity.change(aid,ctx,1)
            self.assertEqual(len(activity._active[gid]),1)
            activity.change(1,ctx,-1)
            self.assertIn(gid,activity._active)
            activity.change(2,ctx,-1)
            self.assertFalse(activity._active)
        with db.db() as conn:
            conn.execute("UPDATE account_groups SET visibility='private' WHERE id=?",(self.gid,))
        self.assertNotIn(self.gid,main.group_cards(dict(id=999,role="user"))["cards"])

    def test_private_account_identity(self):
        import copy
        account = dict(
            id=7, name="hidden",
            profile={"email":"hidden@example.test", "phone":"13800000001",
                     "mobile":"13900000002", "telephone":"13700000003", "plan_type":"free"},
            rules={"test":{"prompt":"custom rule prompt","model":"m"}},
            latest_test={"id":1,"details":{"prompt":"test prompt","response":"test response"}},
            latest_chat={"id":2,"prompt":"chat prompt","response":"chat response","model":"m"},
            daily={"day":{"events":[dict(account_name="hidden")]}},
        )
        public = copy.deepcopy(account)
        main._mask_account(public, {"role":"user"})
        self.assertNotIn("hidden", str(public))
        self.assertEqual(public["profile"], {"plan_type":"free"})
        self.assertNotIn("prompt", public["latest_chat"])
        self.assertNotIn("response", public["latest_chat"])
        self.assertEqual(public["rules"]["test"]["prompt"], "custom rule prompt")
        self.assertEqual(public["latest_test"]["details"]["response"], "test response")
        main._mask_account(account, {"role":"superadmin"})
        self.assertEqual(account["name"],"hidden")
        self.assertEqual(account["profile"]["phone"], "13800000001")
        self.assertEqual(account["profile"]["mobile"], "13900000002")
        self.assertEqual(account["profile"]["telephone"], "13700000003")
        self.assertEqual(account["latest_chat"]["prompt"], "chat prompt")
        self.assertEqual(account["latest_chat"]["response"], "chat response")

    def test_private_account_detail_chats(self):
        aid = db.create_account(
            "zcode", "private-chat",
            {"uid":"private-chat"},
            {"phone":"13800001001","mobile":"13900001002","telephone":"13700001003","plan_type":"free"},
        )
        db.update_account(aid, rules={"test":{"prompt":"custom rule prompt","model":"m"}})
        db.insert_chat(aid, "m", "secret prompt", "secret response", "success", "", 12, 3, None)
        db.insert_run(aid, "test", "manual", "success", "OK", "run ok",
                      {"prompt":"run prompt","response":"run response","model":"m"}, 12)
        viewer_client = TestClient(main.app, headers={"authorization": "Bearer " + auth.create_session(self.uid)})
        admin_client = TestClient(main.app, headers={"authorization": "Bearer " + auth.create_session(self.admin["id"])})
        self.addCleanup(viewer_client.close)
        self.addCleanup(admin_client.close)

        response = viewer_client.get(f"/api/accounts/{aid}")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        account = body["account"]
        self.assertNotIn("phone", account["profile"])
        self.assertNotIn("mobile", account["profile"])
        self.assertNotIn("telephone", account["profile"])
        self.assertEqual(account["profile"], {"plan_type":"free"})
        self.assertNotIn("prompt", account["latest_chat"])
        self.assertNotIn("response", account["latest_chat"])
        chat, = body["chats"]
        self.assertNotIn("prompt", chat)
        self.assertNotIn("response", chat)
        self.assertEqual(chat["model"], "m")
        self.assertEqual(account["rules"]["test"]["prompt"], "custom rule prompt")
        self.assertEqual(body["runs"][0]["details"]["response"], "run response")

        full = admin_client.get(f"/api/accounts/{aid}").json()
        self.assertEqual(full["account"]["profile"]["phone"], "13800001001")
        self.assertEqual(full["account"]["profile"]["mobile"], "13900001002")
        self.assertEqual(full["account"]["profile"]["telephone"], "13700001003")
        self.assertEqual(full["account"]["latest_chat"]["prompt"], "secret prompt")
        self.assertEqual(full["account"]["latest_chat"]["response"], "secret response")
        self.assertEqual(full["chats"][0]["prompt"], "secret prompt")
        self.assertEqual(full["chats"][0]["response"], "secret response")

    def test_private_routes_and_facets(self):
        from app import route_modes, platform_api
        import json
        key = self.key()
        gateway_db.update_group(self.gid, {"members":[{"account_id":self.aid,"model_routes":{"example":"real"}}]})
        platform_db.adjust_user_balance(self.uid, 1)
        self.charge(key, 0.01)
        options = gateway_db.usage_facets(self.uid)
        self.assertEqual(options["model"], ["example"])
        self.assertEqual(gateway_db.usage_facets(self.admin["id"])["key"], [])
        self.assertNotIn("user", options)
        self.assertEqual(gateway_db.list_usage_logs(user_id=self.uid,filters={"model":"missing"}), [])
        rows = gateway_db.list_usage_logs(user_id=self.uid,filters={"key":options["key"][0],"group":"test","status":"200"})
        self.assertEqual(len(rows),1)
        preview = platform_api.api_group_model_pricing(self.gid,key_id=key["id"],user=self.admin)
        self.assertEqual(set(preview["models"][0]["routes"]),set(route_modes.LABELS))
        for token in ("account_name","account_id","option_id","demo"):
            self.assertNotIn(token,json.dumps(preview))
        self.assertEqual(gateway_db._parse_price_prefs('{"example":42}'), {"example":"balanced"})
        for mode in route_modes.LABELS:
            saved = gateway_db.update_gateway_key(key["id"],{"model_price_prefs":{"example":mode}}, user_id=self.uid)
            self.assertEqual(saved["model_price_prefs"],{"example":mode})

    def test_modes_across_large_pool(self):
        from app import route_modes
        members = [dict(account_id=i, account_name="hidden", app="trae", enabled=True) for i in range(1,1001)]
        group = dict(enabled=True, members=members, allowed_models=[])
        with (patch.object(gateway_db, "get_group", return_value=group),
              patch.object(pricing, "member_catalog", return_value={"model":{"_native":"x"}}),
              patch.object(pricing, "resolve_model_price", wraps=pricing.resolve_model_price) as prices):
            result = route_modes.preview(self.gid,{},[],with_routes=True)
            self.assertEqual(prices.call_count,1)
            self.assertEqual(len(result[0]["routes"]),5)
            self.assertNotIn("hidden", str(result))

    def test_native_rate_is_frozen(self):
        key=self.key()
        for rate in (0,0.29,None):
            gateway_db.record_usage(key_id=key["id"],user_id=self.uid,group_id=self.gid,
                account_id=self.aid,protocol="openai",model="m",native_model="native",
                native_multiplier=rate,prompt_tokens=1,completion_tokens=1)
        db.delete_account(self.aid)
        admin_rows=gateway_db.list_usage_logs(user_id=self.uid,is_superadmin=True)
        self.assertEqual([r.get("native_multiplier") for r in admin_rows],[None,0.29,0])
        user_rows=gateway_db.list_usage_logs(user_id=self.uid,is_superadmin=False)
        self.assertEqual([r.get("native_multiplier") for r in user_rows],[None,None,None])

    def test_selected_candidate_multiplier_persisted_in_logs(self):
        import time
        from app import chat, gateway_router
        wb_aid = db.create_account('workbuddy', 'wb-rate', {}, {})
        gid = gateway_db.create_group({'name': 'wb-pool', 'members': [{'account_id': wb_aid}]})['id']
        platform_db.adjust_user_balance(self.uid, 10)
        key, raw = gateway_db.create_gateway_key(self.uid, {'group_id': gid, 'name': 'wb-key'})
        cached_models = {wb_aid: (time.time(), [
            {'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek-V4.1-Flash', 'multiplier': 0.0},
            {'id': 'deepseek-v4-pro', 'name': 'DeepSeek-V4-Pro', 'multiplier': 0.5},
        ])}
        async def fake_stream(aid, req):
            yield {'type': 'delta', 'text': 'ok'}
            yield {'type': 'usage', 'usage': {'prompt_tokens': 12, 'completion_tokens': 4}}
        with (patch.object(chat, '_models_cache', cached_models),
              patch.object(gateway_router, 'health_tracker', gateway_router.HealthTracker()),
              patch.object(gateway_api, '_stream_ide_bridge', fake_stream)):
            cands = gateway_router.select_candidates(gid, model='deepseek-flash', strategy='smart')
            self.assertEqual(cands[0]['upstream_model'], 'deepseek-v4.1-flash')
            self.assertEqual(cands[0]['_multiplier'], 0.0)
            req1 = gateway_protocols.parse_openai_chat({'model': 'deepseek-flash', 'messages': [{'role': 'user', 'content': 'hi'}]})
            info1 = gateway_router.validate_gateway_request(raw, client_ip='127.0.0.1', model='deepseek-flash')
            res1 = asyncio.run(gateway_api._execute_nonstream(req1, info1, '127.0.0.1'))
            self.assertEqual(res1.status_code, 200)
            req2 = gateway_protocols.parse_openai_chat({'model': 'deepseek-v4-pro', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True})
            info2 = gateway_router.validate_gateway_request(raw, client_ip='127.0.0.1', model='deepseek-v4-pro')
            async def run_stream():
                res = await gateway_api._execute_stream(req2, info2, '127.0.0.1')
                return ''.join([part async for part in res.body_iterator])
            self.assertIn('[DONE]', asyncio.run(run_stream()))
        admin_rows = gateway_db.list_usage_logs(key_id=key['id'], is_superadmin=True)
        self.assertEqual([(r['native_model'], r.get('native_multiplier')) for r in admin_rows], [
            ('deepseek-v4-pro', 0.5),
            ('deepseek-v4.1-flash', 0.0),
        ])
        user_rows = gateway_db.list_usage_logs(key_id=key['id'], is_superadmin=False)
        self.assertEqual([r.get('native_multiplier') for r in user_rows], [None, None])

    def test_history_survives_removal(self):
        key,raw = gateway_db.create_gateway_key(self.uid,dict(group_id=self.gid,name="archive-key"))
        context = gateway_db.lookup_gateway_key(raw)["_history"]
        old = self.charge(key,0)
        self.assertTrue(platform_db.log_audit(user_id=self.uid,username="console-user",action="update",
            target_type="group",target_id=self.gid))
        code, = platform_db.create_redeem_codes(dict(name="promo",amount_od=1),created_by=self.admin["id"])
        platform_db.redeem_code_for_user(code["code"],user_id=self.uid)
        db.insert_run(self.aid,"test","manual","success","ok","ok",{},10)
        db.insert_chat(self.aid,"m","test","ok","success","",1,1,None)
        expected = gateway_db.list_usage_logs()[0]
        audits = platform_db.list_audit_logs(is_superadmin=True)
        with db.db() as conn:
            conn.execute("UPDATE users SET username='changed',avatar='changed' WHERE id=?",(self.uid,))
            conn.execute("UPDATE accounts SET name='changed'")
            conn.execute("UPDATE gateway_keys SET name='changed'")
            conn.execute("UPDATE account_groups SET name='changed'")
        self.assertEqual(gateway_db.list_usage_logs()[0],expected)
        self.assertEqual(platform_db.list_audit_logs(is_superadmin=True),audits)
        self.assertTrue(gateway_db.delete_group(self.gid))
        self.assertTrue(db.delete_account(self.aid))
        platform_db.delete_redeem_code(code["id"])
        gateway_db.record_usage(captured=context,key_id=key["id"],user_id=self.uid,group_id=self.gid,
            account_id=self.aid,protocol="openai",model="m",prompt_tokens=1,completion_tokens=0,status_code=499)
        both=gateway_db.list_usage_logs(key_id=key["id"],group_id=self.gid)
        self.assertEqual(len(both),2)
        self.assertEqual(both[-1],expected)
        for row in both:
            self.assertEqual((row["key_name"],row["group_name"],row["account_name"]),("archive-key","test","demo"))
            self.assertEqual(row["group_apps"][0]["id"],"zcode")
            self.assertNotIn(raw,str(row))
        public = gateway_db.list_usage_logs(user_id=self.uid,is_superadmin=False)[0]
        self.assertNotIn("account_name",public)
        self.assertNotIn("archive_json",public)
        self.assertNotIn("avatar",public)
        with db.db() as conn:
            conn.execute("DELETE FROM users WHERE id=?",(self.uid,))
        self.assertEqual(db.list_runs()[0]["account_name"],"demo")
        self.assertEqual(db.list_chats(self.aid)[0]["account_name"],"demo")
        self.assertEqual(platform_db.list_redeem_logs()[0]["code_name"],"promo")
        self.assertEqual(gateway_db.list_usage_logs()[-1],expected)

    def test_zcode_balance(self):
        with patch.object(providers, '_zcode_get', return_value={'plans': [{}], 'availableBalance': 0}):
            self.assertEqual(main.api_balance(self.aid)['values'], {'credits_total': 0, 'plan_count': 1})
        with patch.object(providers, '_zcode_get', side_effect=providers.ProviderError('expired', result='AUTH_EXPIRED')):
            self.assertIn('重新授权', main.api_balance(self.aid, refresh=True)['warning'])
        with patch.object(providers, '_zcode_get', return_value={'plans': []}):
            self.assertNotIn('credits_total', main.api_balance(self.aid, refresh=True)['values'])

    def test_key_change_group(self):
        key = self.key()
        other = gateway_db.create_group({"name":"other", "visibility":"public"})
        private = gateway_db.create_group({"name":"private", "visibility":"exclusive"})
        def move(g):
            return gateway_db.update_gateway_key(key["id"], {"group_id":g["id"], "allowed_models":["demo"]}, user_id=self.uid)
        with self.assertRaises(ValueError):
            move(private)
        saved = move(other)
        self.assertEqual(saved["group_id"], other["id"])
        self.assertEqual(saved["allowed_models"], ["demo"])
        self.assertEqual(main.api_my_groups({"role":"user","id":self.uid})["group_apps"][self.gid][0]["id"], "zcode")

    def test_owner_copy(self):
        key, raw = gateway_db.create_gateway_key(self.uid, {"name":"demo","group_id":self.gid})
        self.assertTrue(key["can_copy"])
        self.assertEqual(gateway_db.owner_key_copy(key["id"], self.uid), raw)
        self.assertIsNone(gateway_db.owner_key_copy(key["id"], self.admin["id"]))
        self.assertNotIn(raw, str(gateway_db.list_gateway_keys(user_id=self.uid)))
        with db.db() as conn:
            conn.execute("UPDATE gateway_keys SET sealed_key=NULL WHERE id=?", (key["id"],))
        self.assertIsNone(gateway_db.owner_key_copy(key["id"], self.uid))
        self.assertFalse(gateway_db.list_gateway_keys(user_id=self.uid)[0]["can_copy"])

    def test_user_audit_scope(self):
        from fastapi import HTTPException
        def issue():
            return gateway_db.create_gateway_key(self.uid,dict(group_id=self.gid,name="test",trace_enabled=True))[1]
        first = issue()
        viewer = {"role":"viewer","id":self.uid}
        patch = main.UserPatchBody(content_audit=True)
        with self.assertRaises(HTTPException):
            main.api_update_user(self.uid,patch,viewer)
        main.api_update_user(self.uid,patch,self.admin)
        self.assertFalse(gateway_db.lookup_gateway_key(first)["trace_enabled"])
        viewer["content_audit"]="pending"
        notice, = main.notices.inbox(viewer)["items"]
        main.notices.mark(notice["id"],True,viewer)
        self.assertFalse(gateway_db.lookup_gateway_key(first)["trace_enabled"])
        self.assertTrue(main.notices.inbox(viewer)["items"][0]["action"])
        main.acknowledge_audit(notice["id"],viewer)
        keys = [first,issue()]
        for raw in keys:
            self.assertTrue(gateway_db.lookup_gateway_key(raw)["trace_enabled"])
        main.api_update_user(self.uid,main.UserPatchBody(content_audit=False),self.admin)
        with self.assertRaises(HTTPException):
            main.acknowledge_audit(notice["id"],viewer)
        for raw in keys:
            self.assertFalse(gateway_db.lookup_gateway_key(raw)["trace_enabled"])

    def test_private_trace(self):
        from app import trace_store
        from fastapi import Request
        from fastapi.responses import JSONResponse, StreamingResponse
        uid = self.admin["id"]
        key, raw = gateway_db.create_gateway_key(uid, dict(group_id=self.gid,name="test",trace_enabled=True),is_superadmin=True)
        self.assertFalse(gateway_db.lookup_gateway_key(raw)["trace_enabled"])
        main.api_update_user(uid,main.UserPatchBody(content_audit=True),self.admin)
        info = gateway_db.lookup_gateway_key(raw)
        self.assertTrue(info["trace_enabled"])
        info["_log_id"] = gateway_db.record_usage(key_id=key["id"],user_id=uid,group_id=self.gid,
            account_id=self.aid,protocol="openai",model="example",native_model="example-native",native_app="zcode",
            prompt_tokens=1,completion_tokens=1)
        item, = gateway_db.list_usage_logs(user_id=uid)
        self.assertEqual(item["native_model"],"example-native")
        self.assertTrue(item["native_icon"])
        request=Request({"type":"http","method":"POST","headers":[(b"authorization",b"private"),(b"user-agent",b"demo")]})
        response=JSONResponse({"text":"hello"})
        trace_store.attach(response,dict(info,trace_enabled=False),{},request)
        self.assertTrue(trace_store._jobs.empty())
        trace_store.attach(response,info,{"password":"private","messages":["hello"]},request)
        trace_store._save(*trace_store._jobs.get_nowait())
        trace_store._jobs.task_done()
        from app import platform_api
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            platform_api._require_superadmin({"role":"viewer"})
        saved=trace_store.read_admin(item["id"])
        self.assertNotIn("private",str(saved))
        self.assertEqual(saved["response"]["text"],"hello")
        self.assertEqual(saved["client"]["user-agent"],"demo")
        async def pieces():
            yield 'data: {"text":"one"}'
            yield 'data: [DONE]'
        async def consume():
            stream=trace_store.attach(StreamingResponse(pieces()),info,{},request)
            return [chunk async for chunk in stream.body_iterator]
        self.assertEqual(len(asyncio.run(consume())),2)
        trace_store._save(*trace_store._jobs.get_nowait())
        trace_store._jobs.task_done()
        self.assertEqual(trace_store.read_admin(item["id"])["response"][0]["text"],"one")

    def test_log_fields(self):
        k = self.key()
        gateway_db.record_usage(key_id=k["id"], user_id=self.uid, group_id=self.gid, account_id=self.aid,
            protocol="openai_responses", model="demo", prompt_tokens=10, completion_tokens=2,
            endpoint="/v1/responses", is_stream=True, client_ip="192.0.2.1",
            reasoning_effort=gateway_api._effort({"reasoning":{"effort":"high"}}))
        row, = gateway_db.list_usage_logs(user_id=self.uid, is_superadmin=False)
        self.assertEqual((row["endpoint"],row["is_stream"],row["reasoning_effort"],row["client_ip"]),
                         ("/v1/responses",1,"high","192.0.2.1"))
        self.assertNotIn("upstream_cost_od",row)
        self.assertNotIn("client_ip",gateway_db.list_usage_logs(is_superadmin=False)[0])
        self.assertEqual(gateway_api._effort({"reasoning_effort":"unknown"}),"")

    def test_account_total_usage_in_overview(self):
        key = self.key()
        self.charge(key, 0)
        gateway_db.record_usage(key_id=key["id"], user_id=self.uid, group_id=self.gid,
            account_id=self.aid, protocol="openai", model="example",
            prompt_tokens=7, completion_tokens=9)
        accounts = main._overview(self.admin)["accounts"]
        account = next(item for item in accounts if item["id"] == self.aid)
        self.assertEqual(account["total_usage"], {"calls": 2, "tokens": 24})
        viewer = {"role": "viewer", "id": self.uid, "permissions": ["accounts:read"]}
        visible = next(item for item in main._overview(viewer)["accounts"] if item["id"] == self.aid)
        self.assertEqual(visible["total_usage"], {"calls": 2, "tokens": 24})
        class Vault:
            def encrypt(self, raw): return b"vault-fixture"
        with patch.object(db, "official_keys_enabled", return_value=True), \
             patch.object(db, "_official_vault", return_value=Vault()):
            official_id = db.create_account(db.OPENAI_APP, "Official fixture",
                {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct-fixture",
                 "email": "hidden@example.test", "plan_type": "free"},
                {"official_auth_mode": "chatgpt_oauth", "plan_type": "free", "email": "hidden@example.test"})
        viewer_cards = {item["id"]: item for item in main._overview(viewer)["accounts"]}
        official = viewer_cards[official_id]
        self.assertEqual(official["name"], f"账户 #{official_id}")
        self.assertNotIn("email", official["profile"])
        self.assertNotIn("credential", official)
        self.assertEqual(official["total_usage"], {"calls": 0, "tokens": 0})
        self.assertIsNone(main._account_access(official_id, viewer))

    def test_card_visibility_is_not_gateway_access(self):
        viewer = {"role":"viewer","id":self.uid,"permissions":["accounts:read"]}
        def ids(user):
            return {g["id"] for g in main._overview(user)["card_groups"]}
        private = gateway_db.create_group({"name":"exclusive","visibility":"exclusive",
            "members":[{"account_id":self.aid}]})["id"]
        self.assertEqual(ids(viewer),{self.gid,private})
        self.assertFalse(gateway_db.user_can_access_group(private,self.uid,False))
        gateway_db.update_group(private,{"enabled":False})
        self.assertEqual(ids(viewer),{self.gid})
        self.assertIn(private,ids(self.admin))

    def test_key_contract(self):
        key = self.key(quota_limit_od=0, rpm_limit=0)
        self.assertIsNone(key['quota_limit_od'])
        self.assertIsNone(key['rpm_limit'])
        self.assertEqual(self.key(quota_od=10, rpm_limit=5)['quota_limit_od'], 10)
        changed = gateway_db.update_gateway_key(key['id'], {'quota_limit_od': 10, 'rpm_limit': 5}, user_id=self.uid)
        self.assertEqual((changed['quota_limit_od'], changed['rpm_limit']), (10, 5))
        for value in (1.5, -1, 100001, True):
            with self.assertRaises(ValueError):
                self.key(rpm_limit=value)

    def test_tariff_wallet(self):
        from app import reconciliation
        from decimal import Decimal
        import json
        gateway_db.upsert_model_price_override('example',dict(input_per_m=2,output_per_m=8,cache_read_per_m=.2,cache_write_per_m=3))
        gateway_db.update_group(self.gid,dict(price_factor=.5))
        platform_db.adjust_user_balance(self.uid,10)
        key=self.key()
        cfg=platform_db.save_account_billing(self.aid,dict(mode="balance",units=100,amount=80))
        frozen=pricing.request_tariff(self.gid,"example",None)
        gateway_db.update_group(self.gid,dict(price_factor=0))
        usage=dict(prompt_tokens=1000000,completion_tokens=100000,cache_read_tokens=500000,cache_write_tokens=100000)
        bill=pricing.calculate_request_billing(self.gid,self.aid,"example",frozen=frozen,**usage)
        self.assertEqual(bill["sale_cost_od"],1)
        self.assertEqual(pricing.calculate_request_billing(self.gid,self.aid,"example",**usage)["sale_cost_od"],0)
        snap=bill["price_snapshot"]
        reconciliation.init()
        snap["meter"].update(request_id="example123",origin="test",reconciliation="pending")
        gateway_db.record_usage(key_id=key["id"],user_id=self.uid,group_id=self.gid,account_id=self.aid,
            protocol="openai",model="example",cost_od=1,price_snapshot=snap,**usage)
        with db.db() as c:
            row=c.execute("SELECT l.*,q.log_id,q.attempt FROM gateway_usage_logs l JOIN usage_receipts q ON q.log_id=l.id").fetchone()
            reconciliation.settle(c,row,(Decimal("0.75"),{}),None,100)
        self.assertEqual(platform_db.get_user_balance(self.uid),9)
        self.assertEqual(platform_db.cost_report(self.aid)["total"]["profit"],.4)
        row = gateway_db.list_usage_logs(user_id=self.uid,is_superadmin=False)[0]
        self.assertEqual(row["group_factor"],.5)
        self.assertNotIn("price_snapshot",row)
        self.charge(key,0)
        self.assertEqual(gateway_db.list_usage_logs(user_id=self.uid)[0]["group_factor"],0)
        platform_db.save_account_billing(self.aid,dict(mode="subscription",start=db.today_str(),end=db.today_str(),amount=.3))
        self.assertEqual(platform_db.cost_report(self.aid)["periods"][0]["profit"],.7)
        self.assertEqual(platform_db.get_user_balance(self.uid),9)

    def test_preview_and_groups(self):
        gateway_db.upsert_model_price_override('example', {'input_per_m': 2, 'output_per_m': 5})
        gateway_db.update_group(self.gid, {"price_factor":0.5})
        preview = pricing.request_tariff(self.gid, 'example', None)
        self.assertEqual(preview["sale"]["output_per_m"], 2.5)
        self.assertEqual(preview["sale"]["input_per_m"], 1)
        group, = gateway_db.list_groups(user_id=self.uid, is_superadmin=False)
        self.assertEqual(set(group), {'id', 'name', 'description', 'member_count', 'visibility', 'price_factor'})
        self.assertEqual(group['visibility'], 'public')
        self.assertEqual(group['member_count'], 1)

    def test_my_groups_visibility_is_scoped(self):
        assigned = gateway_db.create_group({'name': 'assigned', 'visibility': 'exclusive',
                                            'allowed_user_ids': [self.uid]})['id']
        gateway_db.create_group({'name': 'not assigned', 'visibility': 'exclusive'})
        gateway_db.create_group({'name': 'disabled', 'enabled': False})
        payload = main.api_my_groups({'id': self.uid, 'role': 'viewer'})
        self.assertEqual({g['id']: g['visibility'] for g in payload['groups']},
                         {self.gid: 'public', assigned: 'exclusive'})
        self.assertEqual(set(payload['group_apps']), {self.gid, assigned})
        self.assertEqual([g['name'] for g in payload['previews']], ['not assigned'])
        self.assertTrue(payload['previews'][0]['preview'])
        for g in payload['groups']:
            self.assertEqual(set(g), {'id', 'name', 'description', 'member_count', 'visibility', 'price_factor'})

    def test_lifetime_totals(self):
        codes = platform_db.create_redeem_codes({'count': 25, 'amount_od': 1}, created_by=self.admin['id'])
        for item in codes:
            platform_db.redeem_code_for_user(item['code'], user_id=self.uid)
        key = self.key()
        self.charge(key, 0.00000012)
        gateway_db.delete_gateway_key(key['id'], user_id=self.uid)
        self.assertEqual(platform_db.user_totals(self.uid), {'balance_od': 24.99999988, 'total_spent_od': 0.00000012,
                                                             'total_redeemed_od': 25, 'key_count': 0})

    def test_redeem_concurrently(self):
        item, = platform_db.create_redeem_codes({'max_uses': 10, 'amount_od': 3}, created_by=self.admin['id'])

        def redeem(_):
            try:
                platform_db.redeem_code_for_user(item['code'], user_id=self.uid)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(redeem, range(6))), 1)
        self.assertEqual(platform_db.get_user_balance(self.uid), 3)
        self.assertEqual(platform_db.list_redeem_codes()[0]['used_count'], 1)

    def test_concurrent_settlement(self):
        platform_db.adjust_user_balance(self.uid, 2)
        key = self.key(quota_limit_od=1)

        def charge(_):
            try:
                self.charge(key, 0.6)
                return 200
            except gateway_db.SettlementError as error:
                return error.status_code

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sorted(pool.map(charge, range(4))), [200, 429, 429, 429])
        self.assertEqual(platform_db.get_user_balance(self.uid), 1.4)
        self.assertEqual(gateway_db.list_gateway_keys(user_id=self.uid)[0]['used_od'], 0.6)
        with self.assertRaises(gateway_db.SettlementError) as rejected:
            self.charge(self.key(), 1.5)
        self.assertEqual(rejected.exception.status_code, 402)
        gateway_db.update_group(self.gid, {'daily_limit_od': 0.8})
        with self.assertRaises(gateway_db.SettlementError):
            self.charge(self.key(), 0.3)
        self.assertEqual(platform_db.user_totals(self.uid)['total_spent_od'], 0.6)

    def test_stream_budget_and_release(self):
        gateway_db.update_group(self.gid, {"members": [
            {"account_id": self.aid, "model_routes": {"example": "example-native"}}]})
        platform_db.adjust_user_balance(self.uid, 1)
        key = {**self.key(quota_limit_od=0.002), 'group_strategy': 'smart'}
        request = gateway_protocols.parse_plain_chat({'prompt': 'test', 'model': 'example', 'stream': True})
        calls = []

        async def upstream(aid, req):
            calls.append(aid)
            yield {'type': 'delta', 'text': 'ok'}
            yield {'type': 'usage', 'usage': {'prompt_tokens': 4, 'completion_tokens': 2}}

        async def check():
            first = (await gateway_api._execute_stream(request, key, '')).body_iterator
            await anext(first)
            second = (await gateway_api._execute_stream(request, key, '')).body_iterator
            error = ''.join([chunk async for chunk in second])
            self.assertIn('"code": "rate_limit_exceeded"', error)
            self.assertEqual(calls, [self.aid])
            await first.aclose()
            response = await gateway_api._execute_nonstream(request, key, '')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(calls, [self.aid, self.aid])
            # A cancelled stream that already delivered text is billed for the
            # delivered portion instead of being free; the hold is released.
            rows = gateway_db.list_usage_logs(user_id=self.uid)
            rejected = [row for row in rows if row['status_code'] == 429]
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0]['cost_od'], 0)
            cancelled = [row for row in rows if row['status_code'] == 499]
            self.assertEqual(len(cancelled), 1)
            self.assertGreater(cancelled[0]['cost_od'], 0)
            self.assertAlmostEqual(
                platform_db.user_totals(self.uid)['total_spent_od'],
                round(0.000010 + cancelled[0]['cost_od'], 8), places=8,
            )
            with db.db() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM gateway_charge_holds').fetchone()[0], 0)

        with patch.object(gateway_api, '_stream_ide_bridge', upstream):
            asyncio.run(check())

    def test_profile_and_gateway_form(self):
        # Do not enter TestClient as a context manager: startup schedules real jobs.
        client = TestClient(main.app)
        self.addCleanup(client.close)
        result = client.post('/api/auth/login', json={'username': self.admin['username'], 'password': self.password})
        self.assertEqual(result.status_code, 200)
        previous = db.load_settings()
        result = client.put('/api/settings', json={'gateway': {'api_prefix': '/demo/v1'}})
        self.assertEqual(result.status_code, 200)
        settings = db.load_settings()
        self.assertEqual(settings['gateway']['api_prefix'], '/demo/v1')
        self.assertEqual(settings['auth'], previous['auth'])
        result = client.patch('/api/auth/profile', json={'current_password': self.password, 'new_password': secrets.token_urlsafe(18)})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(client.get('/api/auth/me').json()['authenticated'])
        with db.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 1)

    def test_spa_routes(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        for path in ('/accounts', '/profile', '/keys', '/admin/users'):
            res = client.get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertIn('text/html', res.headers.get('content-type', ''))
        self.assertEqual(client.get('/not-a-real-route-xyz').status_code, 404)
