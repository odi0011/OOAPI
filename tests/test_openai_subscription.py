"""OpenAI ChatGPT subscription OAuth/import tests with synthetic secrets only."""
import asyncio
import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, chat, db, gateway_db, gateway_protocols as proto, main, openai_browser, openai_provider, openai_subscription, openai_web_image, platform_db


def b64(value):
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=").decode()


def jwt(claims):
    return b64({"alg": "none", "typ": "JWT"}) + "." + b64(claims) + ".sig"


def access_token(account="acct_fixture", user="user_fixture", email="fixture@example.invalid",
                 plan="plus", exp=None, offset=3600):
    return jwt({
        "email": email,
        "exp": int(time.time()) + (offset if exp is None else exp),
        "sub": user,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account,
            "chatgpt_user_id": user,
            "chatgpt_plan_type": plan,
        },
    })


def token_payload(account="acct_fixture", user="user_fixture", email="fixture@example.invalid",
                  plan="plus", refresh="rt_fixture_secret", offset=3600):
    return {
        "access_token": access_token(account, user, email, plan, offset=offset),
        "refresh_token": refresh,
        "id_token": access_token(account, user, email, plan, offset=offset),
        "expires_in": offset,
        "token_type": "Bearer",
    }


def sse(value):
    return ("data: " + json.dumps(value, separators=(",", ":")) + "\n\n").encode()


class AsyncChunks(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        yield self.content


class SyncChunks(httpx.SyncByteStream):
    def __init__(self, content):
        self.content = content

    def __iter__(self):
        yield self.content


class SubscriptionAPI(unittest.TestCase):
    def test_image_billing(self):
        from app.pricing import image_quote
        cfg = platform_db.save_account_billing(db.create_account("workbuddy","test",{},{}), {"image_mode":"per_call","image_per_call":0.02})
        self.assertEqual(image_quote(cfg,"auto",{})["amount_od"], 0.02)
        with self.assertRaises(ValueError):
            platform_db.normalize_account_billing({"image_mode":"per_call","image_per_call":-1})
        self.assertIsNone(image_quote({}, "auto", {})["amount_od"])
        usage = dict(input_tokens=100, cached_tokens=20, output_tokens=1000)
        self.assertEqual(image_quote({}, "gpt-image-2.6-flare", usage)["amount_od"], 0.030425)

    def test_random_prompts(self):
        saved = db.save_settings({"chat_prompts":["one","two"],"image_prompts":["a","b"]})
        settings = db.load_settings()
        with patch("random.choice", side_effect=lambda pool:pool[-1]):
            self.assertEqual(db.pick_prompt(settings,"chat"), "two")
            self.assertEqual(db.pick_prompt(settings,"image"), "b")
        self.assertEqual(saved["image_rule"]["prompt"],"a")
        self.assertEqual(db.save_settings({"chat_prompt":"old"})["chat_prompts"],["old"])
        self.assertEqual(db.load_settings()["image_prompts"],["a","b"])
        for bad in ([], [" "], ["x"*1001]):
            with self.assertRaises(ValueError):
                db.save_settings({"chat_prompts":bad})

    def test_global_image_rule(self):
        from app import scheduler
        self.assertIn("[百年孤独]", db.load_settings()["image_rule"]["prompt"])
        saved = db.save_settings({"image_rule":{"enabled":False,"interval":90,"prompt":"test image"}})
        self.assertEqual(saved["image_rule"], db.load_settings()["image_rule"])
        self.assertIn("gpt-image-2", db.sanitize_settings(saved)["image_models"])
        with self.assertRaises(ValueError):
            db.save_settings({"image_rule":{"interval":0}})
        aid = db.create_account("workbuddy", "clock", {}, {})
        account = dict(id=aid, app=db.OPENAI_APP, profile=dict(official_auth_mode="chatgpt_oauth"), rules={})
        now = scheduler.datetime.fromtimestamp((30000000+aid*37)*60, db.TZ)
        with patch.object(db, "official_keys_enabled", return_value=True), patch.object(scheduler.threading, "Thread") as thread:
            scheduler._image_slot(account, now, saved)
            thread.assert_not_called()
            account["rules"]["image"] = db.image_rule({"prompt":"own"})
            scheduler._image_slot(account, now, saved)
            self.assertEqual(thread.call_args.kwargs["args"][1]["prompt"], "own")
            scheduler._image_running.discard(aid)

    def test_image_schedule(self):
        from app import scheduler
        from datetime import datetime, timedelta
        aid = db.create_account("workbuddy", "clock", {}, {})
        account = dict(id=aid, app=db.OPENAI_APP, profile=dict(official_auth_mode="chatgpt_oauth"),
                       rules={"test":{"enabled":False}})
        start = datetime(2026, 12, 1, 19, tzinfo=db.TZ)
        start += timedelta(minutes=(aid*37-int(start.timestamp()//60))%300)
        with patch.object(db, "official_keys_enabled", return_value=True), patch.object(scheduler.threading, "Thread") as thread:
            for minute in (0,0,299,300):
                scheduler._image_slot(account, start+timedelta(minutes=minute))
                scheduler._image_running.discard(aid)
            account["rules"] = db.normalize_account_rules({"image":{"enabled":False}})
            scheduler._image_slot(account, start+timedelta(minutes=600))
            self.assertEqual(thread.call_count,2)

    def test_chat_pause_recovery(self):
        from app import gateway_router
        aid = db.create_account("workbuddy", "probe", {}, {})
        gid = gateway_db.create_group(dict(name="pause", members=[dict(account_id=aid)]))["id"]
        def run(kind,status):
            db.insert_run(aid,kind,"schedule",status,"test","test",{},1)
            return gateway_db.get_group(gid)["members"][0]["_paused"]
        self.assertFalse(run("chat","failed"))
        self.assertFalse(run("image","failed"))
        self.assertFalse(run("chat","failed"))
        self.assertFalse(run("chat","failed"))
        self.assertTrue(run("chat","failed"))
        self.assertTrue(run("image","success"))
        with self.assertRaises(gateway_router.GatewayError) as err:
            gateway_router.select_candidates(gid,model="auto")
        self.assertEqual(err.exception.code,"account_suspended")
        self.assertFalse(run("chat","success"))

    def test_preview_window(self):
        aid = db.create_account("workbuddy", "sample", {}, {})
        def insert(kind):
            return db.insert_run(aid, kind, "manual", "success", "OK", "ok", {}, 1,
                                 image_png=b"sample" if kind=="image" else None)
        first = insert("image")
        insert("checkin")
        for _ in range(59):
            insert("chat")
        self.assertEqual(db.recent_runs([aid])[aid][0]["id"], first["id"])
        self.assertTrue(main._status_entry(first)["preview"])
        self.assertEqual(main.test_image_preview(aid, first["id"], self.user).body, b"sample")
        insert("chat")
        self.assertFalse(db.test_image_path(aid, first["id"]).exists())
        self.assertEqual(len(db.recent_runs([aid])[aid]), 60)
        last = insert("image")
        db.delete_account(aid)
        self.assertFalse(db.test_image_path(aid, last["id"]).exists())

    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "panel.db"))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.object(chat, "_official_models_cache", {}))
        self.enterContext(patch.dict(os.environ, {
            "ODAI_OPENAI_KEY_ENABLED": "1",
            "ODAI_OPENAI_CREDENTIAL_KEY": Fernet.generate_key().decode("ascii"),
        }))
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request",
                                       side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                       side_effect=AssertionError("unexpected network")))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.user = {"id": 10, "username": "fixture-admin", "role": "superadmin", "permissions": []}
        self.enterContext(patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: self.user}))
        self.secure = TestClient(main.app, base_url="https://odai.test")
        self.plain = TestClient(main.app, base_url="http://odai.test")
        self.addCleanup(self.secure.close)
        self.addCleanup(self.plain.close)

    def start_login(self, client=None, **extra):
        return (client or self.secure).post("/api/login/start", json={"app": "openai", **extra})

    def test_login_start_is_gated_and_returns_fixed_oauth_url(self):
        self.assertEqual(self.start_login(self.plain).status_code, 403)
        with patch.dict(os.environ, {"ODAI_OPENAI_KEY_ENABLED": "0"}):
            self.assertEqual(self.start_login().status_code, 403)
        response = self.start_login(proxy_id="")
        self.assertEqual(response.status_code, 200, response.text)
        login = response.json()["login"]
        self.assertEqual(login["mode"], "callback")
        self.assertIn("callback_hint", login)
        self.assertNotIn("verifier", login)
        parsed = urlsplit(login["auth_url"])
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path),
                         ("https", "auth.openai.com", "/oauth/authorize"))
        params = parse_qs(parsed.query)
        self.assertEqual(params["client_id"], [openai_subscription.CLIENT_ID])
        self.assertEqual(params["redirect_uri"], [openai_subscription.REDIRECT_URI])
        self.assertEqual(params["scope"], [openai_subscription.SCOPES])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["codex_cli_simplified_flow"], ["true"])
        self.assertEqual(params["id_token_add_organizations"], ["true"])
        self.assertGreaterEqual(len(params["state"][0]), 32)
        self.assertGreaterEqual(len(params["code_challenge"][0]), 43)
        sid = login["id"]
        polled = self.secure.get(f"/api/login/{sid}")
        self.assertEqual(polled.status_code, 200)
        self.assertEqual(polled.json()["login"]["status"], "pending")

    def test_login_callback_exchanges_code_and_never_echoes_or_stores_plaintext(self):
        started = self.start_login().json()["login"]
        state = parse_qs(urlsplit(started["auth_url"]).query)["state"][0]
        payload = token_payload()
        seen = []

        def token_request(form, proxy, timeout=20.0):
            seen.append(dict(form))
            return payload

        with patch.object(openai_subscription, "_token_request", side_effect=token_request):
            wrong = self.secure.post(f"/api/login/{started['id']}/callback",
                                     json={"callback_url": f"http://localhost:1455/auth/callback?code=c&state=wrong"})
            self.assertEqual(wrong.status_code, 400)
            self.assertEqual(seen, [])
            callback = f"http://localhost:1455/auth/callback?code=code-fixture&state={state}"
            response = self.secure.post(f"/api/login/{started['id']}/callback", json={"callback_url": callback})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["login"]
        self.assertEqual(result["status"], "success")
        account = result["account"]
        self.assertEqual(account["app"], "openai")
        self.assertEqual(account["profile"]["official_auth_mode"], "chatgpt_oauth")
        self.assertEqual(account["profile"]["email"], "fixture@example.invalid")
        self.assertEqual(account["profile"]["plan_type"], "plus")
        self.assertEqual(account["profile"]["uid"], "acct_fixture")
        self.assertTrue(account["key_bound"])
        self.assertEqual(seen[0]["grant_type"], "authorization_code")
        self.assertEqual(seen[0]["code"], "code-fixture")
        self.assertEqual(seen[0]["redirect_uri"], openai_subscription.REDIRECT_URI)
        for secret in (payload["access_token"], payload["refresh_token"], payload["id_token"]):
            self.assertNotIn(secret, response.text)
        with db.db() as conn:
            stored = conn.execute("select credential from accounts where id=?", (account["id"],)).fetchone()[0]
        for secret in (payload["access_token"], payload["refresh_token"], payload["id_token"]):
            self.assertNotIn(secret, stored)
        self.assertIn("official_oauth_v1", stored)
        self.assertNotIn("official_key_v1", stored)
        secret = db.get_account_secret(account["id"])
        self.assertEqual(secret["credential"]["auth_mode"], "chatgpt_oauth")
        self.assertEqual(secret["credential"]["refresh_token"], "rt_fixture_secret")
        self.assertEqual(secret["credential"]["access_token"], payload["access_token"])
        self.assertTrue(secret["_official_revision"])
        self.assertTrue(secret["_official_credential_id"])

        # Re-authorizing the same ChatGPT account updates the existing row and replaces the revision.
        revision = secret["_official_revision"]
        started2 = self.start_login().json()["login"]
        state2 = parse_qs(urlsplit(started2["auth_url"]).query)["state"][0]
        with patch.object(openai_subscription, "_token_request", return_value=payload):
            again = self.secure.post(f"/api/login/{started2['id']}/callback", json={
                "callback_url": f"http://localhost:1455/auth/callback?code=code-2&state={state2}"
            })
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["login"]["updated"])
        self.assertEqual(len([a for a in db.list_accounts() if a["app"] == "openai"]), 1)
        self.assertNotEqual(db.official_credential_revision(account["id"]), revision)

    def test_login_start_can_refresh_existing_account_and_rejects_identity_mismatch(self):
        created = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Existing sub", "credential": token_payload()["access_token"],
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        started = self.start_login(account_id=aid).json()["login"]
        state = parse_qs(urlsplit(started["auth_url"]).query)["state"][0]
        with patch.object(openai_subscription, "_token_request", return_value=token_payload(account="acct_other")):
            mismatch = self.secure.post(f"/api/login/{started['id']}/callback", json={
                "callback_url": f"http://localhost:1455/auth/callback?code=code&state={state}"
            })
        self.assertEqual(mismatch.status_code, 400)
        self.assertIn("不一致", mismatch.json()["detail"])
        started2 = self.start_login(account_id=aid, name="Renamed sub").json()["login"]
        state2 = parse_qs(urlsplit(started2["auth_url"]).query)["state"][0]
        with patch.object(openai_subscription, "_token_request", return_value=token_payload(account="acct_fixture")):
            ok = self.secure.post(f"/api/login/{started2['id']}/callback", json={
                "callback_url": f"http://localhost:1455/auth/callback?code=code&state={state2}"
            })
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["login"]["account"]["name"], "Existing sub")
        self.assertEqual(db.get_account(aid)["name"], "Existing sub")
        self.assertEqual(db.get_account(list(a for a in db.list_accounts() if a["app"] == "openai")[0]["id"])["id"], aid)

    def test_import_access_token_plain_and_json_forms(self):
        at = access_token()
        response = self.secure.post("/api/accounts", json={"app": "openai", "name": "AT sub", "credential": at})
        self.assertEqual(response.status_code, 200, response.text)
        account = response.json()["account"]
        self.assertEqual(account["profile"]["official_auth_mode"], "chatgpt_oauth")
        self.assertNotIn(at, response.text)
        self.assertFalse(account["profile"]["has_refresh_token"])
        self.assertEqual(db.get_account_secret(account["id"])["credential"]["access_token"], at)

        auth_json = {
            "OPENAI_API_KEY": None,
            "last_refresh": "2026-12-22T00:00:00Z",
            "tokens": {
                "id_token": access_token(email="json@example.invalid"),
                "access_token": access_token(email="json@example.invalid"),
                "refresh_token": "rt_json_secret",
                "account_id": "acct_fixture",
            },
        }
        response = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "JSON sub", "credential": json.dumps(auth_json),
        })
        self.assertEqual(response.status_code, 200, response.text)
        aid = response.json()["account"]["id"]
        secret = db.get_account_secret(aid)["credential"]
        self.assertEqual(secret["refresh_token"], "rt_json_secret")
        self.assertEqual(db.get_account(aid)["profile"]["email"], "json@example.invalid")

        exported = {"accounts": [{
            "platform": "openai", "type": "oauth",
            "credentials": {
                "access_token": access_token(email="export@example.invalid"),
                "refresh_token": "rt_export_secret",
                "account_id": "acct_fixture",
                "email": "export@example.invalid",
            },
        }]}
        response = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Export sub", "credential": json.dumps(exported),
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(db.get_account_secret(response.json()["account"]["id"])["credential"]["refresh_token"],
                         "rt_export_secret")

    def test_import_refresh_token_exchanges_and_rejects_invalid_inputs(self):
        calls = []

        def token_request(form, proxy, timeout=20.0):
            calls.append(dict(form))
            return token_payload(refresh="rt_rotated")

        with patch.object(openai_subscription, "_token_request", side_effect=token_request) as mock:
            response = self.secure.post("/api/accounts", json={
                "app": "openai", "name": "RT sub", "credential": "rt_only_secret",
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(mock.call_count, 1)
        self.assertEqual(calls[0]["grant_type"], "refresh_token")
        self.assertEqual(calls[0]["refresh_token"], "rt_only_secret")
        self.assertEqual(calls[0]["client_id"], openai_subscription.CLIENT_ID)
        aid = response.json()["account"]["id"]
        secret = db.get_account_secret(aid)["credential"]
        self.assertEqual(secret["refresh_token"], "rt_rotated")

        expired = access_token(offset=-3600)
        cases = [
            ("{bad json", 400),
            (json.dumps({"OPENAI_API_KEY": "sk-proj-fake"}), 400),
            (expired, 400),
            (json.dumps({"tokens": {"access_token": expired}}), 400),
            (json.dumps({"credentials": {"account_id": "acct_fixture"}}), 400),
        ]
        for raw, status in cases:
            result = self.secure.post("/api/accounts", json={"app": "openai", "name": f"bad {status}", "credential": raw})
            self.assertEqual(result.status_code, status, (raw, result.text))
            self.assertNotIn("rt_only_secret", result.text)
            self.assertNotIn("sk-proj-fake", result.text)

        self.assertEqual(self.secure.post("/api/accounts", json={
            "app": "openai", "name": "plain", "credential": access_token(),
        }, headers={}).status_code, 200)
        self.assertEqual(self.plain.post("/api/accounts", json={
            "app": "openai", "name": "plain-http", "credential": access_token(),
        }).status_code, 403)
        with patch.dict(os.environ, {"ODAI_OPENAI_KEY_ENABLED": "0"}):
            self.assertEqual(self.secure.post("/api/accounts", json={
                "app": "openai", "name": "disabled", "credential": access_token(),
            }).status_code, 403)

    def test_import_refresh_token_can_use_configured_proxy(self):
        settings = db.load_settings()
        settings["proxies"] = [{"id": "px_fixture", "region": "US", "url": "http://127.0.0.1:10809", "enabled": True}]
        db.save_settings({"proxies": settings["proxies"]})
        seen = {}

        def token_request(form, proxy, timeout=20.0):
            seen["proxy"] = proxy
            return token_payload()

        with patch.object(openai_subscription, "_token_request", side_effect=token_request):
            response = self.secure.post("/api/accounts", json={
                "app": "openai", "name": "Proxied sub", "credential": "rt_proxy",
                "proxy_id": "px_fixture",
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(seen["proxy"], "http://127.0.0.1:10809")
        self.assertEqual(response.json()["account"]["profile"]["proxy_id"], "px_fixture")
        # Both account types support configured nodes.
        proxied = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Proxied project", "api_key": "sk-proj-fixture-key",
            "proxy_id": "px_fixture",
        })
        self.assertEqual(proxied.status_code, 200, proxied.text)
        account = proxied.json()["account"]
        self.assertEqual(account["profile"]["proxy_id"],"px_fixture")
        url = "/api/accounts/" + str(account["id"])
        self.assertEqual(self.secure.patch(url,json={"dots_enabled":True}).status_code,400)
        self.assertEqual(self.secure.patch(url,json={"proxy_id":"unknown"}).status_code,400)
        self.assertNotIn("proxy_id",self.secure.patch(url,json={"proxy_id":""}).json()["account"]["profile"])

    def test_login_fields_are_encrypted_and_patch_preserves_tokens(self):
        payload = {
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_login_fixture",
            "account_id": "acct_fixture",
            "login_email": "login@example.invalid",
            "login_password": "pw-fixture-123",
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        }
        created = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Login fields", "credential": json.dumps(payload),
        })
        self.assertEqual(created.status_code, 200, created.text)
        for value in ("pw-fixture-123", "JBSWY3DPEHPK3PXP"):
            self.assertNotIn(value, created.text)
        aid = created.json()["account"]["id"]
        secret = db.get_account_secret(aid)
        credential = secret["credential"]
        self.assertEqual(credential["login_email"], "login@example.invalid")
        self.assertEqual(credential["login_password"], "pw-fixture-123")
        self.assertEqual(credential["totp_secret"], "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        for value in ("pw-fixture-123", "JBSWY3DPEHPK3PXP"):
            self.assertNotIn(value, secret["profile"])
        with db.db() as conn:
            stored = conn.execute("select credential from accounts where id=?", (aid,)).fetchone()[0]
        for value in ("pw-fixture-123", "JBSWY3DPEHPK3PXP", "login@example.invalid"):
            self.assertNotIn(value, stored)
        old_at = credential["access_token"]
        old_rt = credential["refresh_token"]
        revision = secret["_official_revision"]

        renamed = self.secure.patch(f"/api/accounts/{aid}", json={"name": "Login renamed"})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        refused = self.plain.patch(f"/api/accounts/{aid}", json={"login_password": "plain-password"})
        self.assertEqual(refused.status_code, 403)
        updated = self.secure.patch(f"/api/accounts/{aid}", json={
            "login_email": "other@example.invalid",
            "login_password": "pw-new-123",
            "totp_secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertNotIn("pw-new-123", updated.text)
        changed = db.get_account_secret(aid)
        self.assertEqual(changed["credential"]["access_token"], old_at)
        self.assertEqual(changed["credential"]["refresh_token"], old_rt)
        self.assertEqual(changed["_official_revision"], revision)
        self.assertEqual(changed["credential"]["login_password"], "pw-new-123")
        self.assertEqual(changed["credential"]["totp_secret"], "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
        bad = self.secure.patch(f"/api/accounts/{aid}", json={"totp_secret": "not-base32!!"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(db.get_account_secret(aid)["credential"]["login_password"], "pw-new-123")

    def test_refresh_and_vault_update_preserve_login_fields(self):
        credential = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=10),
            "refresh_token": "rt_old_fixture",
            "id_token": "",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) + 10,
        })
        credential.update({
            "login_email": "login@example.invalid",
            "login_password": "pw-fixture-123",
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        })
        profile = openai_subscription.profile_from_bundle(credential)
        aid = db.create_account(db.OPENAI_APP, "Login refresh", credential, profile)
        refreshed = token_payload(offset=7200, refresh="rt_new_fixture")
        with patch.object(openai_subscription, "_token_request", return_value=refreshed) as token_mock:
            bundle = openai_subscription.refresh_bundle(
                db.get_account_secret(aid)["credential"], reason="proactive_expiry"
            )
        self.assertEqual(token_mock.call_count, 1)
        self.assertEqual(bundle["login_email"], "login@example.invalid")
        self.assertEqual(bundle["login_password"], "pw-fixture-123")
        self.assertEqual(bundle["totp_secret"], "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        secret = db.get_account_secret(aid)
        # A token-only bundle must not erase login material from the encrypted vault.
        token_only = openai_subscription.credential_from_bundle({
            **refreshed, "account_id": "acct_fixture", "expires_at": int(time.time()) + 7200,
        })
        self.assertTrue(db.update_official_oauth_tokens(aid, secret["_official_credential_id"], token_only))
        stored = db.get_account_secret(aid)
        self.assertEqual(stored["credential"]["access_token"], refreshed["access_token"])
        self.assertEqual(stored["credential"]["login_email"], "login@example.invalid")
        self.assertEqual(stored["credential"]["login_password"], "pw-fixture-123")
        self.assertEqual(stored["credential"]["totp_secret"], "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")

    def test_upstream_401_auth_codes_are_sanitized(self):
        resp = httpx.Response(401, json={"error": {"code": "token_revoked", "message": "secret-body-leak"}})
        with self.assertRaises(openai_provider.OpenAIError) as caught:
            openai_provider._status(resp, resp.content)
        self.assertEqual((caught.exception.status_code, caught.exception.upstream_code),
                         (401, "token_revoked"))
        self.assertIn("token_revoked", caught.exception.message)
        self.assertNotIn("secret-body-leak", caught.exception.message)
        expired = httpx.Response(401, json={"error": {"code": "token_expired", "message": "secret-body-leak"}})
        with self.assertRaises(openai_provider.OpenAIError) as caught:
            openai_provider._status(expired, expired.content)
        self.assertEqual(caught.exception.upstream_code, "token_expired")
        unknown = httpx.Response(401, json={"error": {"code": "weird_code", "message": "secret-body-leak"}})
        with self.assertRaises(openai_provider.OpenAIError) as caught:
            openai_provider._status(unknown, unknown.content)
        self.assertEqual(caught.exception.upstream_code, "")
        self.assertNotIn("weird_code", caught.exception.message)

    def test_revoked_token_triggers_browser_relogin_without_refresh(self):
        payload = {
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_revoked_fixture",
            "account_id": "acct_fixture",
            "login_email": "login@example.invalid",
            "login_password": "pw-fixture-123",
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        }
        created = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Revoked sub", "credential": json.dumps(payload),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        fresh_bundle = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=7200, email="fresh@example.invalid"),
            "refresh_token": "rt_browser_new",
            "id_token": "",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) + 7200,
        })
        fresh_bundle.update({key: payload[key] for key in ("login_email", "login_password", "totp_secret")})

        def fake_reauth(account_id, *, proxy=None):
            secret = db.get_account_secret(account_id)
            self.assertTrue(db.update_official_oauth_tokens(
                account_id, secret["_official_credential_id"], fresh_bundle
            ))
            return db.get_account_secret(account_id) or {}

        with patch.object(openai_browser, "browser_available", return_value=True), \
             patch.object(openai_browser, "reauthenticate_account", side_effect=fake_reauth) as reauth, \
             patch.object(openai_subscription, "_token_request",
                          side_effect=AssertionError("must not refresh revoked token")):
            recovered = chat.recover_official_credential(aid, "token_revoked", proxy="")
        self.assertEqual(reauth.call_count, 1)
        self.assertEqual(recovered["credential"]["access_token"], fresh_bundle["access_token"])
        self.assertEqual(recovered["credential"]["refresh_token"], "rt_browser_new")
        self.assertNotIn("official_reauth_required", recovered["profile"])

    def test_browser_relogin_failure_marks_account_and_cools_down(self):
        payload = {
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_revoked_fixture",
            "account_id": "acct_fixture",
            "login_email": "login@example.invalid",
            "login_password": "pw-fixture-123",
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        }
        created = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Revoked cool", "credential": json.dumps(payload),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        error = openai_browser.BrowserAuthError("login failed", status_code=502, code="browser_login_failed")
        with patch.object(openai_browser, "browser_available", return_value=True), \
             patch.object(openai_browser, "reauthenticate_account", side_effect=error) as reauth, \
             patch.object(openai_subscription, "_token_request",
                          side_effect=AssertionError("must not refresh revoked token")):
            for _ in range(2):
                with self.assertRaises(chat.ChatError) as caught:
                    chat.recover_official_credential(aid, "token_revoked", proxy="")
                self.assertEqual(caught.exception.details["code"], "subscription_reauth_required")
                self.assertEqual(caught.exception.details["status_code"], 401)
        self.assertEqual(reauth.call_count, 1)
        profile = db.get_account_secret(aid)["profile"]
        self.assertTrue(profile["official_reauth_required"])
        self.assertEqual(profile["official_reauth_reason"], "token_revoked")
        self.assertIsInstance(profile["official_reauth_failed_at"], int)
        # Updating login credentials clears the relogin marker/cooldown.
        updated = self.secure.patch(f"/api/accounts/{aid}", json={"login_password": "pw-updated-123"})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertNotIn("official_reauth_required", db.get_account_secret(aid)["profile"])

    def test_browser_reauth_success_clears_marker_and_keeps_login_fields(self):
        credential = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_old_fixture",
            "id_token": "",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) + 7200,
        })
        credential.update({
            "login_email": "login@example.invalid",
            "login_password": "pw-fixture-123",
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        })
        aid = db.create_account(db.OPENAI_APP, "Reauth success", credential,
                                openai_subscription.profile_from_bundle(credential))
        db.set_official_reauth_state(aid, True, reason="token_revoked", failed_at=time.time())
        fresh = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_fresh_fixture",
            "id_token": "",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) + 7200,
        })
        with patch.object(openai_browser, "browser_oauth_bundle", return_value=fresh):
            updated = openai_browser.reauthenticate_account(aid, proxy="")
        self.assertEqual(updated["credential"]["refresh_token"], "rt_fresh_fixture")
        self.assertEqual(updated["credential"]["login_password"], "pw-fixture-123")
        self.assertEqual(updated["credential"]["totp_secret"], "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        self.assertNotIn("official_reauth_required", updated["profile"])
        with db.db() as conn:
            locks = conn.execute("select count(*) from official_oauth_refresh_locks").fetchone()[0]
        self.assertEqual(locks, 0)

    def test_browser_reauth_rejects_account_mismatch(self):
        credential = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_old_fixture",
            "id_token": "",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) + 7200,
        })
        credential.update({
            "login_email": "login@example.invalid",
            "login_password": "pw-fixture-123",
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        })
        aid = db.create_account(db.OPENAI_APP, "Mismatch sub", credential,
                                openai_subscription.profile_from_bundle(credential))
        wrong = openai_subscription.credential_from_bundle({
            "access_token": access_token(account="acct_other", offset=7200),
            "refresh_token": "rt_other",
            "id_token": "",
            "account_id": "acct_other",
            "expires_at": int(time.time()) + 7200,
        })
        with patch.object(openai_browser, "browser_oauth_bundle", return_value=wrong):
            with self.assertRaises(openai_browser.BrowserAuthError) as caught:
                openai_browser.reauthenticate_account(aid, proxy="")
        self.assertEqual(caught.exception.code, "account_mismatch")
        stored = db.get_account_secret(aid)
        self.assertEqual(stored["credential"]["refresh_token"], "rt_old_fixture")
        with db.db() as conn:
            locks = conn.execute("select count(*) from official_oauth_refresh_locks").fetchone()[0]
        self.assertEqual(locks, 0)

    def test_update_oauth_account_import_and_rename(self):
        created = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Sub edit", "credential": access_token(email="old@example.invalid"),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        old_rev = db.official_credential_revision(aid)
        renamed = self.secure.patch(f"/api/accounts/{aid}", json={"name": "Sub renamed"})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()["account"]["name"], "Sub renamed")
        self.assertEqual(db.official_credential_revision(aid), old_rev)

        new_json = json.dumps({
            "access_token": access_token(email="new@example.invalid"),
            "refresh_token": "rt_new_secret",
            "account_id": "acct_fixture",
        })
        replaced = self.secure.patch(f"/api/accounts/{aid}", json={"credential": new_json})
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual(replaced.json()["account"]["profile"]["email"], "new@example.invalid")
        self.assertNotEqual(db.official_credential_revision(aid), old_rev)
        self.assertEqual(db.get_account_secret(aid)["credential"]["refresh_token"], "rt_new_secret")

        # OAuth accounts cannot be switched to project keys through PATCH.
        refused = self.secure.patch(f"/api/accounts/{aid}", json={"api_key": "sk-proj-fixture-key"})
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(db.get_account_secret(aid)["credential"]["auth_mode"], "chatgpt_oauth")

    def test_refresh_is_single_flight_and_preserves_revision(self):
        bundle = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=30),
            "refresh_token": "rt_old",
            "id_token": "",
            "account_id": "acct_fixture",
            "user_id": "user_fixture",
            "email": "fixture@example.invalid",
            "plan_type": "plus",
            "expires_at": int(time.time()) + 30,
        })
        profile = openai_subscription.profile_from_bundle(bundle)
        aid = db.create_account(db.OPENAI_APP, "Refresh sub", bundle, profile)
        revision = db.official_credential_revision(aid)
        new_payload = token_payload(refresh="rt_new", offset=7200)
        calls = []

        def token_request(form, proxy, timeout=20.0):
            calls.append(dict(form))
            return new_payload

        with patch.object(openai_subscription, "_token_request", side_effect=token_request):
            fresh = chat.ensure_official_credential(aid)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["refresh_token"], "rt_old")
        self.assertEqual(calls[0]["refresh_reason"], "proactive_expiry")
        self.assertEqual(fresh["credential"]["access_token"], new_payload["access_token"])
        self.assertEqual(fresh["credential"]["refresh_token"], "rt_new")
        self.assertEqual(db.official_credential_revision(aid), revision)
        with patch.object(openai_subscription, "_token_request", side_effect=AssertionError("must not refresh")):
            second = chat.ensure_official_credential(aid)
        self.assertEqual(second["credential"]["access_token"], new_payload["access_token"])
        with db.db() as conn:
            locks = conn.execute("select count(*) from official_oauth_refresh_locks").fetchone()[0]
        self.assertEqual(locks, 0)

    def test_expired_token_without_refresh_fails_safely(self):
        bundle = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=-60),
            "refresh_token": "",
            "id_token": "",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) - 60,
        })
        aid = db.create_account(db.OPENAI_APP, "AT only expired", bundle,
                                openai_subscription.profile_from_bundle(bundle))
        with self.assertRaises(chat.ChatError) as caught:
            chat.ensure_official_credential(aid)
        self.assertEqual(caught.exception.details["code"], "subscription_reauth_required")
        self.assertEqual(caught.exception.details["status_code"], 401)
        self.assertNotIn(bundle["access_token"], caught.exception.message)

    def test_import_expired_access_token_with_refresh_token_refreshes(self):
        stale = json.dumps({
            "access_token": access_token(offset=-3600),
            "refresh_token": "rt_stale",
            "account_id": "acct_fixture",
        })
        fresh = token_payload(offset=7200, refresh="rt_fresh")
        with patch.object(openai_subscription, "_token_request", return_value=fresh) as token_mock:
            response = self.secure.post("/api/accounts", json={
                "app": "openai", "name": "Stale JSON", "credential": stale,
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(token_mock.call_count, 1)
        self.assertEqual(token_mock.call_args[0][0]["refresh_token"], "rt_stale")
        aid = response.json()["account"]["id"]
        self.assertEqual(db.get_account_secret(aid)["credential"]["refresh_token"], "rt_fresh")

    def test_plain_http_superadmin_can_rename_but_cannot_replace_credentials(self):
        created = self.secure.post("/api/accounts", json={
            "app": "openai", "name": "Rename before", "credential": access_token(),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        old_credential = db.get_account_secret(aid)["credential"]
        renamed = self.plain.patch(f"/api/accounts/{aid}", json={"name": "Rename after"})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()["account"]["name"], "Rename after")
        replaced = self.plain.patch(f"/api/accounts/{aid}", json={"credential": access_token(email="x@example.invalid")})
        self.assertEqual(replaced.status_code, 403)
        self.assertEqual(db.get_account_secret(aid)["credential"], old_credential)


class SubscriptionTransport(unittest.TestCase):
    def test_zcode_encrypted_include(self):
        for effort in ("none","high",None):
            body = dict(input="hello", model="gpt-6-luna", store=False, stream=True,
                        include=["reasoning.encrypted_content"])
            if effort:
                body["reasoning"] = {"effort":effort}
            self.assertFalse(openai_provider.unsupported_options("openai_responses",body,"chatgpt_oauth"))
            req = proto.parse_openai_responses(body)
            req.native_input = body
            req.extra = {"reasoning_effort":effort}
            self.assertEqual(openai_provider._subscription_request(req)[1]["include"],body["include"])
        for bad in ("reasoning.encrypted_content",["other"],["reasoning.encrypted_content","other"]):
            self.assertTrue(openai_provider.unsupported_options("openai_responses",dict(body,include=bad),"chatgpt_oauth"))

    def test_unsupported_options_for_oauth_are_strict(self):
        chat_body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        self.assertFalse(openai_provider.unsupported_options("openai", chat_body, auth_mode="chatgpt_oauth"))
        self.assertFalse(openai_provider.unsupported_options("openai", {**chat_body, "temperature": 0.2}))
        self.assertTrue(openai_provider.unsupported_options(
            "openai", {**chat_body, "temperature": 0.2}, auth_mode="chatgpt_oauth"))
        self.assertTrue(openai_provider.unsupported_options(
            "openai", {**chat_body, "messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
            auth_mode="chatgpt_oauth"))
        responses_body = {"model": "m", "input": "hello", "reasoning": {"effort": "high"}}
        self.assertFalse(openai_provider.unsupported_options(
            "openai_responses", responses_body, auth_mode="chatgpt_oauth"))
        self.assertTrue(openai_provider.unsupported_options(
            "openai_responses", {"model": "m", "input": [{"type": "reasoning"}]}, auth_mode="chatgpt_oauth"))

    def test_oauth_catalogue_uses_chatgpt_backend_headers(self):
        captured = []

        def handler(request):
            captured.append((request.method, str(request.url), dict(request.headers)))
            return httpx.Response(200, json={"models": [
                {"slug": "gpt-5.4", "display_name": "GPT-5.4", "context_window": 400000},
                {"slug": "gpt-image-1"},
                {"slug": "codex-auto-review"},
                {"slug": "hidden-model", "visibility": "hide"},
                {"slug": "gpt-5.4"},
            ]})

        def fake_client(*args, **kwargs):
            return httpx.Client(transport=httpx.MockTransport(handler))

        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}
        with patch.object(openai_provider, "_sync_client", side_effect=fake_client):
            models = openai_provider.list_models(cred)
        self.assertEqual([m["id"] for m in models], ["gpt-5.4", "hidden-model"])
        self.assertTrue(models[1]["upstream_hidden"])
        self.assertEqual(models[0]["context_length"], 400000)
        method, url, headers = captured[0]
        parsed = urlsplit(url)
        self.assertEqual((method, parsed.scheme, parsed.netloc, parsed.path),
                         ("GET", "https", "chatgpt.com", "/backend-api/codex/models"))
        self.assertEqual(parse_qs(parsed.query)["client_version"], [openai_subscription.CLIENT_VERSION])
        self.assertEqual(headers["authorization"], "Bearer at-fixture")
        self.assertEqual(headers["chatgpt-account-id"], "acct_fixture")
        self.assertEqual(headers["originator"], openai_subscription.ORIGINATOR)
        self.assertEqual(headers["version"], openai_subscription.CLIENT_VERSION)
        self.assertEqual(headers["openai-beta"], "responses=experimental")
        self.assertIn(openai_subscription.ORIGINATOR + "/", headers["user-agent"])

    def test_oauth_complete_translates_chat_into_streamed_responses(self):
        captured = []
        reply = (
            sse({"type": "response.output_text.delta", "delta": "hello"}) +
            sse({"type": "response.completed", "response": {
                "id": "resp_fixture", "object": "response", "model": "gpt-5.4", "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "hello"},
                ]}],
                "usage": {"input_tokens": 12, "output_tokens": 3, "input_tokens_details": {"cached_tokens": 2}},
            }})
        )

        def handler(request):
            captured.append((request.method, str(request.url), dict(request.headers), json.loads(request.content)))
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=httpx.AsyncByteStream() if False else AsyncChunks(reply))

        def fake_async_client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        req = proto.CanonicalRequest(
            "openai", "gpt-5.4",
            [{"role": "system", "content": "be brief"},
             {"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "lookup", "description": "find",
                                                      "parameters": {"type": "object", "properties": {}}}}],
            tool_choice={"type": "function", "function": {"name": "lookup"}},
            max_tokens=64,
            extra={"reasoning_effort": "high"},
        )
        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}
        with patch.object(openai_provider, "_async_client", side_effect=fake_async_client):
            text, calls, finish, usage, reasoning = asyncio.run(openai_provider.complete(req, cred, 30))
        self.assertEqual((text, calls, finish, reasoning), ("hello", None, "stop", ""))
        self.assertEqual(usage["prompt_tokens"], 12)
        self.assertEqual(usage["completion_tokens"], 3)
        self.assertEqual(usage["cache_read_tokens"], 2)
        method, url, headers, body = captured[0]
        self.assertEqual((method, url), ("POST", "https://chatgpt.com/backend-api/codex/responses"))
        self.assertEqual(headers["authorization"], "Bearer at-fixture")
        self.assertEqual(headers["chatgpt-account-id"], "acct_fixture")
        self.assertEqual(headers["accept"], "text/event-stream")
        self.assertEqual(headers["openai-beta"], "responses=experimental")
        self.assertEqual(headers["originator"], openai_subscription.ORIGINATOR)
        self.assertEqual(headers["version"], openai_subscription.CLIENT_VERSION)
        self.assertTrue(headers["session-id"])
        self.assertEqual(headers["thread-id"], headers["x-client-request-id"])
        self.assertTrue(headers["x-codex-installation-id"])
        self.assertEqual(body["model"], "gpt-5.4")
        self.assertIs(body["stream"], True)
        self.assertIs(body["store"], False)
        self.assertEqual(body["max_output_tokens"], 64)
        self.assertEqual(body["prompt_cache_key"], headers["session-id"])
        self.assertEqual(body["client_metadata"], {
            "x-codex-installation-id": headers["x-codex-installation-id"],
            "originator": openai_subscription.ORIGINATOR,
            "session_id": headers["session-id"],
            "thread_id": headers["thread-id"],
            "x-codex-window-id": headers["x-codex-window-id"],
        })
        self.assertEqual(body["instructions"], "be brief")
        self.assertEqual(body["reasoning"], {"effort": "high"})
        self.assertEqual(body["input"], [{"type": "message", "role": "user",
                                         "content": [{"type": "input_text", "text": "hi"}]}])
        self.assertEqual(body["tool_choice"], {"type": "function", "name": "lookup"})
        self.assertEqual(body["tools"][0]["name"], "lookup")
        self.assertEqual(body["tools"][0]["parameters"], {"type": "object", "properties": {}})

    def test_oauth_stream_emits_deltas_and_usage(self):
        reply = (
            sse({"type": "response.output_text.delta", "delta": "hi"}) +
            sse({"type": "response.completed", "response": {
                "id": "resp_fixture", "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "hi"},
                ]}],
                "usage": {"input_tokens": 5, "output_tokens": 1},
            }})
        )

        def handler(request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=AsyncChunks(reply))

        def fake_async_client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        req = proto.CanonicalRequest("openai", "gpt-5.4", [{"role": "user", "content": "hi"}], stream=True)
        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}

        async def collect():
            return [event async for event in openai_provider.stream(req, cred, 30)]

        with patch.object(openai_provider, "_async_client", side_effect=fake_async_client):
            events = asyncio.run(collect())
        self.assertEqual([e["type"] for e in events], ["delta", "usage", "finish"])
        self.assertEqual(events[0]["text"], "hi")
        self.assertEqual(events[1]["usage"]["prompt_tokens"], 5)
        self.assertEqual(events[-1]["reason"], "stop")

    def test_oauth_panel_stream_uses_subscription_transport(self):
        reply = (
            sse({"type": "response.output_text.delta", "delta": "panel"}) +
            sse({"type": "response.completed", "response": {
                "id": "resp_fixture", "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "panel"},
                ]}],
                "usage": {"input_tokens": 4, "output_tokens": 1},
            }})
        )

        def handler(request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=SyncChunks(reply))

        def fake_sync_client(*args, **kwargs):
            return httpx.Client(transport=httpx.MockTransport(handler))

        req = proto.CanonicalRequest("openai", "gpt-5.4", [{"role": "user", "content": "hi"}], stream=True)
        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}
        with patch.object(openai_provider, "_sync_client", side_effect=fake_sync_client):
            events = list(openai_provider.panel_stream(req, cred))
        self.assertEqual(events[:2], [{"type": "request"}, {"type": "connected"}])
        self.assertTrue(any(e.get("type") == "delta" and e.get("text") == "panel" for e in events))
        self.assertTrue(any(e.get("type") == "finish" and e.get("reason") == "stop" for e in events))

    def test_token_request_sends_expected_json_and_never_exposes_upstream_body(self):
        seen = []

        class FakeClient:
            def __init__(self, **kwargs):
                seen.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, data=None, json=None):
                seen.append({"url": url, "data": dict(data or {}), "json": dict(json or {})})
                return httpx.Response(400, json={"error": {"code": "refresh_token_invalidated", "message": "secret-token-leak"}})

        with patch.object(openai_subscription.httpx, "Client", FakeClient):
            with self.assertRaises(openai_subscription.SubscriptionError) as caught:
                openai_subscription.refresh_bundle({"refresh_token": "rt_fixture", "account_id": "acct_fixture"},
                                                   reason="proactive_expiry")
        self.assertEqual(caught.exception.code, "subscription_reauth_required")
        self.assertEqual(caught.exception.upstream_code, "refresh_token_invalidated")
        self.assertIn("refresh_token_invalidated", caught.exception.message)
        self.assertNotIn("secret-token-leak", caught.exception.message)
        self.assertNotIn("rt_fixture", caught.exception.message)
        request_call = seen[1]
        self.assertEqual(request_call["url"], openai_subscription.TOKEN_URL)
        self.assertEqual(request_call["json"]["grant_type"], "refresh_token")
        self.assertEqual(request_call["json"]["client_id"], openai_subscription.CLIENT_ID)
        self.assertEqual(request_call["json"]["refresh_reason"], "proactive_expiry")
        self.assertNotIn("scope", request_call["json"])
        self.assertEqual(seen[0]["headers"]["originator"], openai_subscription.ORIGINATOR)
        self.assertEqual(seen[0]["headers"]["Content-Type"], "application/json")

    def test_refresh_bundle_respects_earliest_refresh_window_and_records_it(self):
        data = token_payload(offset=7200, refresh="rt_rotated")
        data["earliest_refresh_at"] = int(time.time()) + 777600
        with patch.object(openai_subscription, "_token_request", return_value=data) as token_mock:
            bundle = openai_subscription.refresh_bundle({"refresh_token": "rt_old", "account_id": "acct_fixture"},
                                                        reason="proactive_expiry")
        self.assertEqual(token_mock.call_count, 1)
        self.assertEqual(bundle["refresh_token"], "rt_rotated")
        self.assertEqual(bundle["earliest_refresh_at"], data["earliest_refresh_at"])
        credential = openai_subscription.credential_from_bundle(bundle)
        self.assertEqual(credential["earliest_refresh_at"], data["earliest_refresh_at"])


class SubscriptionGateway(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "gateway.db"))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.object(chat, "_official_models_cache", {}))
        self.enterContext(patch.object(chat, "_models_generation", {}))
        self.enterContext(patch.dict(os.environ, {
            "ODAI_OPENAI_KEY_ENABLED": "1",
            "ODAI_OPENAI_CREDENTIAL_KEY": Fernet.generate_key().decode("ascii"),
        }))
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request",
                                       side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                                       side_effect=AssertionError("unexpected network")))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = auth.register_user("fixture-sub-admin", "fixture-password-123")
        self.user = auth.register_user("fixture-sub-user", "fixture-password-123")
        self.enterContext(patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: self.admin}))
        self.client = TestClient(main.app, base_url="https://odai.test")
        self.addCleanup(self.client.close)
        self.wire = []

        def models(request):
            self.assertEqual((request.method, str(request.url).split("?")[0]),
                             ("GET", "https://chatgpt.com/backend-api/codex/models"))
            self.assertEqual(request.headers["chatgpt-account-id"], "acct_fixture")
            return httpx.Response(200, json={"models": [{"slug": "gpt-5.4", "display_name": "GPT-5.4", "supported_reasoning_levels":[{"effort":"medium"},{"effort":"max"}],"default_reasoning_level":"medium"}]})

        def generate(request):
            self.wire.append((request.method, str(request.url), dict(request.headers), json.loads(request.content)))
            return self._reply()

        self.enterContext(patch.object(openai_provider, "_sync_client", side_effect=lambda *a, **k:
            httpx.Client(transport=httpx.MockTransport(models))))
        self.enterContext(patch.object(openai_provider, "_async_client", side_effect=lambda *a, **k:
            httpx.AsyncClient(transport=httpx.MockTransport(generate))))

    def _reply(self):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=AsyncChunks(
            sse({"type": "response.output_text.delta", "delta": "sub reply"}) +
            sse({"type": "response.completed", "response": {
                "id": "resp_sub", "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "sub reply"},
                ]}],
                "usage": {"input_tokens": 100, "output_tokens": 20,
                          "input_tokens_details": {"cached_tokens": 40}},
            }})
        ))

    def snapshot(self):
        with db.db() as conn:
            wallet = conn.execute("select balance_od from users where id=?", (self.user["id"],)).fetchone()[0]
            holds = conn.execute("select count(*) from gateway_charge_holds").fetchone()[0]
            logs = [dict(r) for r in conn.execute("select * from gateway_usage_logs order by id")]
        return wallet, holds, logs

    def test_image_gateway_charge(self):
        aid = self.client.post("/api/accounts",json=dict(app="openai",name="image",credential=access_token(offset=7200))).json()["account"]["id"]
        g = gateway_db.create_group(dict(name="images", members=[dict(account_id=aid)], allowed_models=["gpt-image-2"]))
        _,raw = gateway_db.create_gateway_key(self.user["id"],dict(name="probe",group_id=g["id"]))
        with db.db() as c:
            c.execute("update users set balance_od=1 where id=?", (self.user["id"],))
        headers={"Authorization":"Bearer "+raw}
        sample="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        def call(mid="gpt-image-2"):
            return self.client.post("/v1/images/generations",headers=headers,json=dict(model=mid,prompt="test"))
        with patch.object(chat,"_official_proxy",return_value="http://localhost:1234"), patch.object(openai_provider,"generate_test_image",return_value=sample) as gen:
            self.assertEqual(call("gpt-image-1").status_code,403)
            self.assertEqual(call().status_code,503)
            gen.assert_not_called()
            platform_db.save_account_billing(aid,dict(image_mode="per_call",image_per_call=.05))
            result=call()
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()["data"][0]["b64_json"],sample)
            gen.side_effect=openai_provider.OpenAIError("failed",403)
            failure=call()
            self.assertEqual(failure.status_code,503)
            self.assertNotIn("failed",failure.text)
        wallet,holds,logs=self.snapshot()
        self.assertEqual(logs[-1]["status_code"],403)
        self.assertEqual((wallet,holds),(.95,0))
        self.assertEqual([l["cost_od"] for l in logs],[0,.05,0])
        self.assertEqual(logs[1]["protocol"],"openai_images")

    def test_scheduled_and_batch_tests(self):
        from app import service
        account = self.client.post("/api/accounts", json={
            "app":"openai", "name":"schedule", "credential":access_token(offset=7200)
        }).json()["account"]
        aid = account["id"]
        self.assertTrue(account["enabled_test"])
        self.assertFalse(account["enabled_checkin"])
        path = f"/api/accounts/{aid}"
        rule = {"test_type":"status","mode":"interval","times":[],"interval":35,"enabled":True}
        self.assertEqual(self.client.patch(path,json={"rules":{"test":rule}}).status_code,200)
        status = service.run_account_job(aid,"test","schedule")
        self.assertEqual(status["status"],"success",status)
        rule.update(test_type="model",model="gpt-5.4",prompt="test")
        self.assertEqual(self.client.patch(path,json={"rules":{"test":rule}}).status_code,200)
        with patch.object(openai_provider,"panel_stream",return_value=iter([
                {"type":"request"},{"type":"delta","text":"OK"}])):
            result = service.run_account_job(aid,"test","schedule")
            self.assertEqual((result["kind"],result["status"]),("chat","success"))
        with patch.object(service,"run_accounts_async",return_value=1) as run:
            self.client.post("/api/actions/run-all",json={"kind":"test"})
            self.assertIn(aid,run.call_args.args[0])
        rule.update(enabled=False)
        self.client.patch(path,json={"rules":{"test":rule}})
        self.assertFalse(db.get_account(aid)["enabled_test"])
        self.client.patch(path,json={"rules":{}})
        self.assertTrue(db.get_account(aid)["enabled_test"])

    def test_subscription_account_chat_test_stream(self):
        created = self.client.post("/api/accounts", json={
            "app": "openai", "name": "Panel test sub", "credential": access_token(offset=7200),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]

        def fake_panel(req, credential, timeout=60.0, proxy=None):
            self.assertEqual(req.model, "gpt-5.4")
            yield {"type": "connected"}
            yield {"type": "delta", "text": "pong"}
            yield {"type": "usage", "usage": {
                "prompt_tokens": 4, "completion_tokens": 1,
                "cache_read_tokens": 0, "cache_write_tokens": 0,
            }}
            yield {"type": "finish", "reason": "stop"}

        with patch.object(openai_provider, "panel_stream", side_effect=fake_panel) as mocked:
            response = self.client.post(f"/api/accounts/{aid}/chat/stream", json={
                "model": "gpt-5.4", "prompt": "ping", "mode": "regular",
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(mocked.call_count, 1)
        events = [json.loads(line[len("data: "):]) for line in response.text.splitlines()
                  if line.startswith("data: ")]
        self.assertIn("pong", "".join(str(e.get("text") or "") for e in events))
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["run"]["status"], "success")
        self.assertEqual(done["chat"]["response"], "pong")

    def test_panel_session_isolation(self):
        aid = self.client.post("/api/accounts", json={"app":"openai","name":"session-test",
            "credential":access_token(plan="free",offset=7200)}).json()["account"]["id"]
        path = f"/api/accounts/{aid}/images/generations"
        body = {"model":"gpt-image-2","prompt":"test"}
        with patch.dict(main.app.dependency_overrides, {}, clear=True):
            invalid = self.client.post(path,json=body)
            self.assertEqual(invalid.status_code,401)
            self.assertEqual(invalid.headers.get("X-ODAI-Session"),"invalid")
            self.client.cookies.set(auth.COOKIE_NAME,auth.create_session(self.admin["id"]))
            with patch.object(chat,"_official_proxy",return_value="http://localhost:1234"), patch.object(
                    chat,"ensure_official_credential",side_effect=chat.ChatError("token_revoked",details={"status_code":401})):
                rejected = self.client.post(path,json=body)
            self.assertEqual(rejected.status_code,502,rejected.text)
            self.assertEqual(rejected.headers.get("X-ODAI-Upstream-Status"),"401")
            self.assertNotIn("X-ODAI-Session",rejected.headers)
            self.assertIn("token_revoked",rejected.text)
            self.assertEqual(db.list_runs(aid,10)[0]["details"]["status_code"],401)
            self.assertTrue(self.client.get("/api/auth/me").json()["authenticated"])

    def test_smart_effort(self):
        from app import key_test
        created = self.client.post("/api/accounts", json={"app":"openai","name":"effort","credential":access_token(offset=7200)})
        aid = created.json()["account"]["id"]
        platform_db.save_account_billing(aid, {"mode":"standard","sale_markup_pct":0.0})
        gateway_db.upsert_model_price_override("gpt-5.4", {"input_per_m":10.0,"output_per_m":20.0,"cache_read_per_m":2.0})
        self.client.get(f"/api/accounts/{aid}/models?refresh=true")
        gid = gateway_db.create_group({"name":"effort","members":[{"account_id":aid}]})["id"]
        platform_db.adjust_user_balance(self.user["id"],10.0)
        rows = chat.official_gateway_catalog(aid)[1]
        spec = key_test._merge_model_spec("gpt-5.4",[("openai",rows[0])],None,None,"/v1")
        self.assertEqual(spec["reasoning"]["levels"],["medium","max"])
        for smart, requested, expected, stream in [(True,"ultra","medium",True),(True,"max","max",False),(False,"ultra","ultra",False)]:
            key,raw = gateway_db.create_gateway_key(self.user["id"],{"group_id":gid,"name":requested+str(smart),"smart_adapt":smart})
            resp = self.client.post("/v1/responses",headers={"Authorization":"Bearer "+raw},
                json={"model":"gpt-5.4","input":"hi","reasoning":{"effort":requested},"stream":stream})
            self.assertEqual(resp.status_code,200,resp.text[:160])
            self.assertEqual(self.wire[-1][-1]["reasoning"]["effort"],expected)
            for admin in (True,False):
                log = gateway_db.list_usage_logs(user_id=self.user["id"],is_superadmin=admin)[0]
                self.assertEqual(log["reasoning_effort"],requested)
                self.assertEqual(log.get("effective_effort"),expected if requested!=expected else None)

    def test_oauth_gateway_chat_bills_and_refreshes_before_request(self):
        at = access_token(offset=7200)
        created = self.client.post("/api/accounts", json={
            "app": "openai", "name": "Gateway sub", "credential": at,
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        platform_db.save_account_billing(aid, {"mode": "standard", "sale_markup_pct": 0.0})
        gateway_db.upsert_model_price_override("gpt-5.4", {
            "input_per_m": 10.0, "output_per_m": 20.0, "cache_read_per_m": 2.0,
        })
        listed = self.client.get(f"/api/accounts/{aid}/models?refresh=true")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual([m["id"] for m in listed.json()["models"]], ["gpt-5.4"])
        public = "public-sub-gpt"
        gid = gateway_db.create_group({
            "name": "Subscription group",
            "members": [{"account_id": aid, "model_routes": {public: "gpt-5.4"}}],
            "allowed_models": [public],
        })["id"]
        key, raw = gateway_db.create_gateway_key(self.user["id"], {"group_id": gid, "name": "sub-client"})
        platform_db.adjust_user_balance(self.user["id"], 10.0)

        response = self.client.post("/v1/chat/completions",
            headers={"Authorization": "Bearer " + raw},
            json={"model": public, "messages": [{"role": "user", "content": "hi"}],
                  "max_completion_tokens": 32})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "sub reply")
        self.assertEqual(len(self.wire), 1)
        method, url, headers, body = self.wire[0]
        self.assertEqual((method, url), ("POST", "https://chatgpt.com/backend-api/codex/responses"))
        self.assertEqual(headers["authorization"], "Bearer " + at)
        self.assertEqual(headers["chatgpt-account-id"], "acct_fixture")
        self.assertEqual(headers["originator"], openai_subscription.ORIGINATOR)
        self.assertTrue(body["stream"])
        self.assertFalse(body["store"])
        self.assertEqual(body["model"], "gpt-5.4")
        wallet, holds, logs = self.snapshot()
        self.assertEqual((holds, len(logs)), (0, 1))
        self.assertEqual((logs[0]["status_code"], logs[0]["prompt_tokens"], logs[0]["completion_tokens"]),
                         (200, 100, 20))
        expected = (60 * 10 + 40 * 2 + 20 * 20) / 1_000_000
        self.assertAlmostEqual(logs[0]["cost_od"], expected, places=7)
        self.assertAlmostEqual(wallet, 10.0 - expected, places=7)

        # Make the stored token near expiry; the next request must refresh first without invalidating the directory.
        secret = db.get_account_secret(aid)
        revision = db.official_credential_revision(aid)
        near_bundle = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=20),
            "refresh_token": "rt_old_gateway",
            "id_token": "",
            "account_id": "acct_fixture",
            "user_id": "user_fixture",
            "email": "fixture@example.invalid",
            "plan_type": "plus",
            "expires_at": int(time.time()) + 20,
        })
        self.assertTrue(db.update_official_oauth_tokens(aid, secret["_official_credential_id"], near_bundle))
        self.assertEqual(db.official_credential_revision(aid), revision)
        refreshed = token_payload(offset=7200, refresh="rt_new_gateway")
        with patch.object(openai_subscription, "_token_request", return_value=refreshed) as token_mock:
            response2 = self.client.post("/v1/chat/completions",
                headers={"Authorization": "Bearer " + raw},
                json={"model": public, "messages": [{"role": "user", "content": "again"}]})
        self.assertEqual(response2.status_code, 200, response2.text)
        self.assertEqual(token_mock.call_count, 1)
        self.assertEqual(self.wire[-1][2]["authorization"], "Bearer " + refreshed["access_token"])
        stored = db.get_account_secret(aid)
        self.assertEqual(stored["credential"]["refresh_token"], "rt_new_gateway")
        self.assertEqual(db.official_credential_revision(aid), revision)
        self.assertTrue(chat.cached_official_catalog(aid) is not None)
        wallet, holds, logs = self.snapshot()
        self.assertEqual((holds, len(logs)), (0, 2))
        self.assertEqual(logs[-1]["status_code"], 200)


    def _sub_group_key(self, aid, public="public-sub-gpt"):
        platform_db.save_account_billing(aid, {"mode": "standard", "sale_markup_pct": 0.0})
        gateway_db.upsert_model_price_override("gpt-5.4", {
            "input_per_m": 10.0, "output_per_m": 20.0, "cache_read_per_m": 2.0,
        })
        listed = self.client.get(f"/api/accounts/{aid}/models?refresh=true")
        self.assertEqual(listed.status_code, 200, listed.text)
        gid = gateway_db.create_group({
            "name": "Recovery group",
            "members": [{"account_id": aid, "model_routes": {public: "gpt-5.4"}}],
            "allowed_models": [public],
        })["id"]
        _key, raw = gateway_db.create_gateway_key(self.user["id"], {"group_id": gid, "name": "recovery-client"})
        platform_db.adjust_user_balance(self.user["id"], 10.0)
        return raw

    def test_gateway_retries_token_expired_with_one_refresh(self):
        payload = {
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_expired_old",
            "account_id": "acct_fixture",
        }
        created = self.client.post("/api/accounts", json={
            "app": "openai", "name": "Expired retry", "credential": json.dumps(payload),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        raw = self._sub_group_key(aid)
        refreshed = token_payload(offset=7200, refresh="rt_expired_new")
        calls = []

        def handler(request):
            calls.append(request.headers.get("authorization"))
            if len(calls) == 1:
                return httpx.Response(401, json={"error": {"code": "token_expired", "message": "secret-body"}})
            return self._reply()

        with patch.object(openai_provider, "_async_client", side_effect=lambda *a, **k:
                          httpx.AsyncClient(transport=httpx.MockTransport(handler))), \
             patch.object(openai_subscription, "_token_request", return_value=refreshed) as token_mock:
            response = self.client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + raw},
                json={"model": "public-sub-gpt", "messages": [{"role": "user", "content": "hi"}],
                      "max_completion_tokens": 32})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "sub reply")
        self.assertEqual(token_mock.call_count, 1)
        self.assertEqual(token_mock.call_args[0][0]["refresh_token"], "rt_expired_old")
        self.assertEqual(token_mock.call_args[0][0]["refresh_reason"], "unauthorized_recovery")
        self.assertEqual(calls, ["Bearer " + payload["access_token"], "Bearer " + refreshed["access_token"]])
        stored = db.get_account_secret(aid)
        self.assertEqual(stored["credential"]["refresh_token"], "rt_expired_new")
        self.assertNotIn("official_reauth_required", stored["profile"])

    def test_gateway_retries_token_revoked_via_browser_relogin_without_refresh(self):
        payload = {
            "access_token": access_token(offset=7200),
            "refresh_token": "rt_revoked_old",
            "account_id": "acct_fixture",
            "login_email": "login@example.invalid",
            "login_password": "pw-fixture-123",
            "totp_secret": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        }
        created = self.client.post("/api/accounts", json={
            "app": "openai", "name": "Revoked gateway", "credential": json.dumps(payload),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        raw = self._sub_group_key(aid)
        fresh = openai_subscription.credential_from_bundle({
            "access_token": access_token(offset=7200, email="fresh@example.invalid"),
            "refresh_token": "rt_browser_new",
            "id_token": "",
            "account_id": "acct_fixture",
            "expires_at": int(time.time()) + 7200,
        })
        calls = []

        def fake_reauth(account_id, *, proxy=None):
            secret = db.get_account_secret(account_id)
            self.assertTrue(db.update_official_oauth_tokens(
                account_id, secret["_official_credential_id"], fresh
            ))
            return db.get_account_secret(account_id) or {}

        def handler(request):
            calls.append(request.headers.get("authorization"))
            if len(calls) == 1:
                return httpx.Response(401, json={"error": {"code": "token_revoked", "message": "secret-body"}})
            return self._reply()

        with patch.object(openai_browser, "browser_available", return_value=True), \
             patch.object(openai_browser, "reauthenticate_account", side_effect=fake_reauth) as reauth, \
             patch.object(openai_subscription, "_token_request",
                          side_effect=AssertionError("must not refresh revoked token")), \
             patch.object(openai_provider, "_async_client", side_effect=lambda *a, **k:
                          httpx.AsyncClient(transport=httpx.MockTransport(handler))):
            response = self.client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + raw},
                json={"model": "public-sub-gpt", "messages": [{"role": "user", "content": "hi"}],
                      "max_completion_tokens": 32})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(reauth.call_count, 1)
        self.assertEqual(calls, ["Bearer " + payload["access_token"], "Bearer " + fresh["access_token"]])
        stored = db.get_account_secret(aid)
        self.assertEqual(stored["credential"]["refresh_token"], "rt_browser_new")
        self.assertEqual(stored["credential"]["login_password"], "pw-fixture-123")
        self.assertEqual(stored["credential"]["totp_secret"], "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        self.assertNotIn("official_reauth_required", stored["profile"])

    def test_free_image_probe_uses_web_route(self):
        created = self.client.post("/api/accounts", json={
            "app": "openai", "name": "Free image sub",
            "credential": access_token(plan="free", offset=7200),
        })
        self.assertEqual(created.status_code, 200, created.text)
        aid = created.json()["account"]["id"]
        sample = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        seen = {}
        def fake_generate(credential, prompt, proxy, *, model, diagnostics, plan_type, size, quality):
            seen.update(model=model, prompt=prompt, diagnostics=dict(diagnostics), plan_type=plan_type)
            diagnostics["endpoint"] = "/backend-api/f/conversation"
            return sample
        with patch.object(chat, "_official_proxy", return_value="http://localhost:1234"), \
             patch.object(openai_provider, "generate_test_image", side_effect=fake_generate):
            response = self.client.post(f"/api/accounts/{aid}/images/generations", json={
                "model": "gpt-image-2", "prompt": "draw a blue circle",
            })
            from app import main
            main._run_image_probe(aid, main.ImageProbe(model="gpt-image-2", prompt="test"), trigger="schedule")
            self.assertEqual(db.list_runs(aid, 10)[0]["trigger"], "schedule")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["b64_json"], sample)
        self.assertEqual(seen["plan_type"], "free")
        self.assertEqual(seen["model"], "gpt-image-2")
        runs = db.list_runs(aid, 10)
        self.assertEqual(runs[0]["kind"], "image")
        self.assertEqual(runs[0]["details"]["endpoint"], "/backend-api/f/conversation")


if __name__ == "__main__":
    unittest.main()


class SubscriptionMimeTest(unittest.TestCase):
    def test_missing_type_only_allowed_for_successful_subscription(self):
        accepts = openai_provider._accept_event_stream
        self.assertTrue(accepts(httpx.Response(200), True))
        self.assertFalse(accepts(httpx.Response(200), False))
        self.assertFalse(accepts(httpx.Response(204), True))
        self.assertFalse(accepts(httpx.Response(200, headers={'content-type': 'text/html'}), True))
        with self.assertRaises(openai_provider.OpenAIError):
            list(openai_provider._Decoder(True).finish_events())


class SubscriptionUsageTest(unittest.TestCase):
    def test_points_and_window_are_separate(self):
        cred = {"auth_mode":"chatgpt_oauth","access_token":"at-fixture","account_id":"acct_fixture"}
        with patch.object(openai_provider, "_sync_client") as factory:
            get = factory.return_value.__enter__.return_value.get
            for amount in (None, "0", "12.5"):
                get.return_value = httpx.Response(200, json={
                    "credits":{"balance":amount}, "email":"private",
                    "rate_limit":{"primary_window":{"used_percent":25,"limit_window_seconds":86400}}})
                expected = {"remaining_percent":75, "window_seconds":86400,
                            "windows":[{"seconds":86400,"remaining":75}]}
                if amount is not None:
                    expected["credit_balance"] = float(amount)
                self.assertEqual(openai_provider.subscription_usage(cred, "http://localhost:1234"), expected)
                factory.assert_called_with(10, "http://localhost:1234")


    def test_image_generation_quota_is_read_from_conversation_init(self):
        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}
        reset = "2026-12-24T06:02:04.387619+00:00"
        client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
            "credits": {"balance": None},
            "rate_limit": {"primary_window": {"used_percent": 0, "limit_window_seconds": 2592000}},
            "limits_progress": [
                {"feature_name": "file_upload", "remaining": 15},
                {"feature_name": "image_gen", "remaining": 25, "reset_after": reset},
            ],
        })))
        with patch.object(openai_provider, "_sync_client", return_value=client) as factory:
            values = openai_provider.subscription_usage(cred, "http://localhost:1234")
        self.assertEqual(values["image_gen_remaining"], 25)
        self.assertEqual(values["image_gen_reset_after"], reset)
        self.assertEqual(values["windows"], [{"seconds": 2592000, "remaining": 100}])
        factory.assert_called_once_with(10, "http://localhost:1234")

    def test_conversation_init_quota_is_best_effort(self):
        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}
        def handler(request):
            if request.url.path == "/backend-api/conversation/init":
                return httpx.Response(403, json={"detail": "Forbidden"})
            return httpx.Response(200, json={"credits": {"balance": None}, "rate_limit": {}})
        with patch.object(openai_provider, "_sync_client", return_value=httpx.Client(
                transport=httpx.MockTransport(handler))):
            values = openai_provider.subscription_usage(cred, "http://localhost:1234")
        self.assertNotIn("image_gen_remaining", values)
        self.assertNotIn("image_gen_reset_after", values)

    def test_conversation_init_missing_image_feature_is_zero(self):
        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}
        def handler(request):
            if request.url.path == "/backend-api/conversation/init":
                return httpx.Response(200, json={"limits_progress": [
                    {"feature_name": "file_upload", "remaining": 3},
                ]})
            return httpx.Response(200, json={"credits": {"balance": None}, "rate_limit": {}})
        with patch.object(openai_provider, "_sync_client", return_value=httpx.Client(
                transport=httpx.MockTransport(handler))):
            values = openai_provider.subscription_usage(cred, "http://localhost:1234")
        self.assertEqual(values["image_gen_remaining"], 0)

    def test_conversation_init_rejects_invalid_image_quota_values(self):
        cred = {"auth_mode": "chatgpt_oauth", "access_token": "at-fixture", "account_id": "acct_fixture"}
        for progress in ({"feature_name": "image_gen", "remaining": True},
                         {"feature_name": "image_gen", "remaining": -1},
                         {"feature_name": "image_gen", "remaining": "25"},
                         "invalid"):
            def handler(request, progress=progress):
                if request.url.path == "/backend-api/conversation/init":
                    return httpx.Response(200, json={"limits_progress": [progress]})
                return httpx.Response(200, json={"credits": {"balance": None}, "rate_limit": {}})
            with patch.object(openai_provider, "_sync_client", return_value=httpx.Client(
                    transport=httpx.MockTransport(handler))):
                values = openai_provider.subscription_usage(cred, "http://localhost:1234")
            self.assertNotIn("image_gen_remaining", values)


class HiddenCatalogTest(unittest.TestCase):
    def test_hidden_rows_are_display_only(self):
        import time
        from app import chat
        rows = openai_provider._subscription_models({"models": [
            {"slug": "codex-auto-review", "visibility":"hide"},
            {"slug": "gpt-6-luna", "visibility":"list"},
            {"slug": "gpt-reserve", "visibility":"hide"},
        ]})
        with patch.dict(chat._official_models_cache,{123:(time.time(),rows,"rev")}), \
             patch.object(chat.db, "official_credential_revision", return_value="rev"), \
             patch.object(chat.dot_bridge, "is_enabled", return_value=False):
            self.assertEqual(len(chat.cached_official_catalog(123, include_hidden=True)[1]),3)
            self.assertEqual([m["id"] for m in chat.cached_official_catalog(123)[1]],["gpt-6-luna"])
            self.assertEqual([m["id"] for m in chat._with_dot_model(123, rows)],["gpt-6-luna"])

    def test_both_windows_keep_zero_and_ignore_invalid_credits(self):
        cred = {"auth_mode":"chatgpt_oauth","access_token":"at-fixture","account_id":"acct_fixture"}
        with patch.object(openai_provider, "_sync_client") as factory:
            factory.return_value.__enter__.return_value.get.return_value = httpx.Response(200, json={
                "credits":{"balance":None,"has_credits":False},
                "rate_limit":{"primary_window":{"used_percent":100,"limit_window_seconds":18000},
                              "secondary_window":{"used_percent":2.5,"limit_window_seconds":604800,"reset_at":1800000000}}})
            values = openai_provider.subscription_usage(cred, "http://localhost:1234")
            self.assertNotIn("credit_balance", values)
            self.assertEqual(values["windows"], [{"seconds":18000,"remaining":0},
                              {"seconds":604800,"remaining":97.5,"reset_at":1800000000}])


class ImageProbeTest(unittest.TestCase):
    credential = {"auth_mode":"chatgpt_oauth","access_token":"at-fixture","account_id":"acct_fixture"}

    def test_image_transport(self):
        import base64
        sample = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        def handler(req):
            self.assertEqual(req.url.path, "/backend-api/codex/images/generations")
            self.assertEqual(json.loads(req.content)["model"],"gpt-image-2")
            return httpx.Response(200,json={"data":[{"b64_json":sample}]})
        with patch.object(openai_provider,"_sync_client",return_value=httpx.Client(transport=httpx.MockTransport(handler))) as client:
            self.assertEqual(openai_provider.generate_test_image(self.credential,"test","http://localhost:1234"),sample)
            client.assert_called_once_with(120,"http://localhost:1234")

    def test_reject_text_and_forbidden(self):
        for status, expected in [(200,502),(403,403)]:
            with patch.object(openai_provider,"_sync_client",return_value=httpx.Client(
                    transport=httpx.MockTransport(lambda req:httpx.Response(status,text="not a picture")))):
                with self.assertRaises(openai_provider.OpenAIError) as error:
                    openai_provider.generate_test_image(self.credential,"test","http://localhost:1234")
                self.assertEqual(error.exception.status_code,expected)

    def test_image_trace(self):
        for detail in ("Forbidden", "echo sk-secret test prompt"):
            trace = {}
            def handler(request):
                return httpx.Response(403, json={"detail": detail}, headers={"x-request-id":"req_123","cf-ray":"abc-DFW"})
            with patch.object(openai_provider, "_sync_client", return_value=httpx.Client(transport=httpx.MockTransport(handler))):
                with self.assertRaises(openai_provider.OpenAIError) as exc:
                    openai_provider.generate_test_image(self.credential, "test prompt", "http://localhost:1234", diagnostics=trace)
                self.assertIn("Request ID req_123", str(exc.exception))
                self.assertEqual(trace["request_id"], "req_123")
                self.assertEqual(trace["cf_ray"], "abc-DFW")
                self.assertEqual(trace.get("upstream_message"), "Forbidden" if detail=="Forbidden" else None)
                self.assertNotIn("secret", str(trace)+str(exc.exception))

    def test_no_direct_image(self):
        with patch.object(openai_provider,"_sync_client") as client:
            with self.assertRaises(openai_provider.OpenAIError):
                openai_provider.generate_test_image(self.credential,"test",None)
            client.assert_not_called()

    def test_free_plan_web_image_flow(self):
        import base64
        sample = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        file_id = "file_00000000abcdef0123456789abcdef01"
        calls = []
        def stream_body():
            lines = [
                b'data: "v1"\n\n',
                ('data: ' + json.dumps({"type": "resume_conversation_token", "conversation_id": "conv_fixture"}) + '\n\n').encode(),
                ('data: ' + json.dumps({"type": "message", "conversation_id": "conv_fixture",
                    "message": {"author": {"role": "tool"}, "content": {"content_type": "multimodal_text",
                    "parts": [{"asset_pointer": "file-service://" + file_id}]}}}) + '\n\n').encode(),
                b'data: [DONE]\n\n',
            ]
            return b"".join(lines)
        def handler(request):
            calls.append((request.method, request.url.path))
            path = request.url.path
            if path == "/backend-api/sentinel/chat-requirements/prepare":
                self.assertEqual(request.method, "POST")
                body = json.loads(request.content)
                self.assertTrue(body["p"].startswith("gAAAAAC"))
                return httpx.Response(200, json={
                    "prepare_token": "prepare_fixture",
                    "proofofwork": {"required": True, "seed": "seed_fixture", "difficulty": "0f"},
                    "turnstile": {"required": True, "dx": "unused"},
                })
            if path == "/backend-api/sentinel/chat-requirements/finalize":
                body = json.loads(request.content)
                self.assertEqual(body["prepare_token"], "prepare_fixture")
                self.assertTrue(body["proof_token"].startswith("gAAAAAB"))
                self.assertEqual(body["turnstile_token"], "")
                return httpx.Response(200, json={"token": "requirements_fixture"})
            if path == "/backend-api/f/conversation/prepare":
                self.assertEqual(request.headers["openai-sentinel-chat-requirements-token"], "requirements_fixture")
                self.assertTrue(request.headers["openai-sentinel-proof-token"].startswith("gAAAAAB"))
                self.assertEqual(request.headers["chatgpt-account-id"], "acct_fixture")
                body = json.loads(request.content)
                self.assertEqual(body["system_hints"], ["picture_v2"])
                self.assertEqual(body["partial_query"]["content"]["parts"], ["draw a blue circle"])
                return httpx.Response(200, json={"conduit_token": "conduit_fixture"})
            if path == "/backend-api/f/conversation":
                self.assertEqual(request.headers["x-conduit-token"], "conduit_fixture")
                self.assertEqual(request.headers["accept"], "text/event-stream")
                body = json.loads(request.content)
                self.assertEqual(body["messages"][0]["content"]["parts"], ["draw a blue circle"])
                return httpx.Response(200, headers={"content-type": "text/event-stream", "x-request-id": "web_req_1"},
                                      content=stream_body())
            if path == f"/backend-api/files/{file_id}/download":
                self.assertEqual(request.headers["authorization"], "Bearer at-fixture")
                self.assertEqual(request.headers["chatgpt-account-id"], "acct_fixture")
                return httpx.Response(200, json={"download_url": "https://files.example.test/out.png"})
            if request.url.host == "files.example.test" and path == "/out.png":
                self.assertTrue(request.headers["user-agent"].startswith("Mozilla/5.0"))
                self.assertEqual(request.headers["origin"], "https://chatgpt.com")
                self.assertNotIn("authorization", request.headers)
                self.assertNotIn("chatgpt-account-id", request.headers)
                return httpx.Response(200, content=base64.b64decode(sample))
            raise AssertionError((request.method, str(request.url)))

        def web_client(proxy, timeout):
            self.assertEqual(proxy, "http://localhost:1234")
            return httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)

        trace = {}
        with patch.object(openai_web_image, "_web_client", side_effect=web_client), \
             patch.object(openai_provider, "_sync_client", side_effect=AssertionError("must not use codex image api")):
            encoded = openai_provider.generate_test_image(
                self.credential, "draw a blue circle", "http://localhost:1234",
                model="gpt-image-2", diagnostics=trace, plan_type="free",
            )
        self.assertEqual(encoded, sample)
        self.assertEqual(trace["endpoint"], "/backend-api/f/conversation")
        self.assertEqual(trace["upstream_status"], 200)
        self.assertEqual(trace["request_id"], "web_req_1")
        self.assertIn(("POST", "/backend-api/f/conversation"), calls)
        self.assertNotIn(("/", "/backend-api/codex/images/generations"), calls)

    def test_free_plan_web_image_errors_are_sanitized(self):
        def handler(request):
            return httpx.Response(403, json={"detail": "Forbidden", "message": "sk-secret prompt"})
        with patch.object(openai_web_image, "_web_client",
                          side_effect=lambda proxy, timeout: httpx.Client(transport=httpx.MockTransport(handler))):
            with self.assertRaises(openai_provider.OpenAIError) as error:
                openai_provider.generate_test_image(
                    self.credential, "secret prompt", "http://localhost:1234", plan_type="free",
                )
        self.assertEqual((error.exception.status_code, error.exception.code), (403, "upstream_permission"))
        self.assertNotIn("sk-secret", str(error.exception))
        self.assertNotIn("secret prompt", str(error.exception))

    def test_seven_image_routes(self):
        self.assertEqual(len(openai_provider.IMAGE_TEST_MODELS), 7)
        for model in openai_provider.IMAGE_TEST_MODELS:
            def handler(request):
                data = json.loads(request.content)
                if model == "gpt-image-1":
                    self.assertTrue(request.url.path.endswith("/responses"))
                    self.assertEqual(request.headers["openai-beta"], "responses=experimental")
                    self.assertEqual(data["tools"][0]["model"], model)
                    return httpx.Response(200,content=b'data: {"type":"response.completed","response":{"output":[]}}')
                self.assertNotIn("openai-beta", request.headers)
                self.assertEqual(request.headers["accept"], "application/json")
                self.assertTrue(request.url.path.endswith("/images/generations"))
                self.assertEqual(data["model"],model)
                return httpx.Response(403)
            with patch.object(openai_provider,"_sync_client",return_value=httpx.Client(transport=httpx.MockTransport(handler))):
                with self.assertRaises(openai_provider.OpenAIError) as error:
                    openai_provider.generate_test_image(self.credential,"test","http://localhost:1234",model)
                if model == "gpt-image-1":
                    self.assertIn("没有返回图片", str(error.exception))
                self.assertEqual(error.exception.status_code,502 if model=="gpt-image-1" else 403)
