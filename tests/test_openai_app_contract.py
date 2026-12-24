"""OpenAI app public contract. All credentials and catalogues below are synthetic.

No service, production database, official key, or internet connection is required.
The admin tests run through ASGI; transport tests inject HTTPX's MockTransport.
"""
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, chat, db, gateway_db, main, platform_db


KEY_A = "sk-proj-odai-regression-fixture-only-0001"
KEY_B = "sk-proj-odai-regression-fixture-only-0002"


class OfficialAccountAPI(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        scratch = Path(temporary)
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "panel.db"))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.dict(os.environ, {"ODAI_OPENAI_KEY_ENABLED": "1", "ODAI_OPENAI_CREDENTIAL_KEY": Fernet.generate_key().decode("ascii")}))
        # A non-mocked attempt to reach an upstream is a test failure.
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("unexpected network")))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.user = {"id": 10, "username": "fixture-admin", "role": "superadmin", "permissions": []}
        self.enterContext(patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: self.user}))
        # Not using lifespan: no scheduler, model poll or auxiliary service.
        self.secure = TestClient(main.app, base_url="https://odai.test")
        self.plain = TestClient(main.app, base_url="http://odai.test")
        self.addCleanup(self.secure.close)
        self.addCleanup(self.plain.close)

    def create(self, client=None, **values):
        data = {"app": "openai", "name": "Fixture project", "api_key": KEY_A, **values}
        return (client or self.secure).post("/api/accounts", json=data)

    def metadata(self, client):
        response = client.get("/api/overview")
        self.assertEqual(response.status_code, 200)
        rows = response.json()["apps"]
        self.assertEqual(len(rows), len({i["id"] for i in rows}), "duplicate application id")
        return {row["id"]: row for row in rows}

    def test_official_is_distinct_and_existing_accounts_keep_their_ids(self):
        rows = self.metadata(self.secure)
        self.assertIn("openai", list(rows))
        self.assertTrue(rows["openai"]["chat_supported"])
        self.assertIs(rows["openai"]["credential_entry_enabled"], True)
        for relay in ("sub2api", "newapi", "oneapi"):
            self.assertIn(relay, rows)
        self.assertIs(self.metadata(self.plain)["openai"]["credential_entry_enabled"], False)
        viewer = {"id": 11, "username": "fixture-viewer", "role": "viewer",
                  "permissions": ["accounts:read"]}
        with patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: viewer}):
            self.assertIs(self.metadata(self.secure)["openai"]["credential_entry_enabled"], True)

    def test_official_account_uses_the_bundled_openai_logo(self):
        icon = self.metadata(self.secure)["openai"]["icon"]
        self.assertEqual(icon, "/static/icons/models/openai.svg")
        response = self.plain.get(icon)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"].split(";")[0], "image/svg+xml")
        self.assertIn("<title>OpenAI</title>", response.text)

    def test_disabled_credential_entry_has_no_row(self):
        with patch.dict(os.environ, {"ODAI_OPENAI_KEY_ENABLED": "0"}):
            self.assertIs(self.metadata(self.secure)["openai"]["credential_entry_enabled"], False)
            result = self.create()
        self.assertEqual(result.status_code, 403)
        self.assertNotIn(KEY_A, result.text)
        self.assertEqual(db.list_accounts(), [])

    def test_plain_http_does_not_accept_official_project_key(self):
        result = self.create(self.plain)
        self.assertEqual(result.status_code, 403)
        self.assertNotIn(KEY_A, result.text)
        self.assertEqual(db.list_accounts(), [])

    def test_invalid_account_forms_only_return_static_field_details(self):
        incomplete = self.secure.post("/api/accounts", json={"app": "openai", "api_key": KEY_A})
        self.assertEqual(incomplete.status_code, 422)
        self.assertEqual(incomplete.json()["detail"], [
            {"loc": ["body", "name"], "type": "missing", "msg": "Field required"},
        ])
        self.assertNotIn(KEY_A, incomplete.text)
        self.assertEqual(db.list_accounts(), [])

        created = self.create()
        self.assertEqual(created.status_code, 200)
        detail = f'/api/accounts/{created.json()["account"]["id"]}'
        invalid = self.secure.patch(detail, json={"api_key": [KEY_B]})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["detail"], [
            {"loc": ["body", "api_key"], "type": "string_type", "msg": "Input should be a valid string"},
        ])
        self.assertNotIn(KEY_B, invalid.text)

        malformed = self.secure.post(
            "/api/accounts", headers={"Content-Type": "application/json"}, content='{"name":',
        )
        self.assertEqual(malformed.status_code, 422)
        [error] = malformed.json()["detail"]
        self.assertEqual(set(error), {"loc", "type", "msg"})
        self.assertEqual((error["loc"][0], error["type"], error["msg"]), ("body", "json_invalid", "Invalid JSON"))


    def test_key_is_never_echoed_on_create_read_rename_or_rotation(self):
        result = self.create()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn(KEY_A, result.text)
        aid = result.json()["account"]["id"]
        detail = f"/api/accounts/{aid}"
        with db.db() as conn:
            stored = conn.execute("select credential from accounts where id=?", (aid,)).fetchone()[0]
        self.assertNotIn(KEY_A, stored, "public API keys must not be stored in plaintext")
        self.assertEqual(db.get_account_secret(aid)["credential"]["api_key"], KEY_A)
        for response in (self.secure.get(detail), self.secure.patch(detail, json={"name": "Updated fixture"})):
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn(KEY_A, response.text)
        self.assertEqual(db.get_account_secret(aid)["credential"]["api_key"], KEY_A)
        refused = self.plain.patch(detail, json={"api_key": KEY_B})
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn(KEY_B, refused.text)
        self.assertEqual(db.get_account_secret(aid)["credential"]["api_key"], KEY_A)
        rotated = self.secure.patch(detail, json={"api_key": KEY_B})
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertEqual(db.get_account_secret(aid)["credential"]["api_key"], KEY_B)
        for needle in (KEY_A, KEY_B):
            self.assertNotIn(needle, rotated.text)
            self.assertNotIn(needle, self.secure.get(detail).text)

    def test_account_writer_cannot_silently_select_a_different_service_profile(self):
        # A URL editable in relay accounts is not a valid field for official keys.
        result = self.create(base_url="https://relay.example.test/v1")
        self.assertEqual(result.status_code, 400)
        self.assertNotIn(KEY_A, result.text)
        self.assertEqual(db.list_accounts(), [])

    def test_adding_official_preserves_existing_relay_and_group_mapping(self):
        credential = {"api_key": "fixture-legacy-relay-key", "base_url": "https://relay.example.test"}
        old_id = db.create_account("oneapi", "Existing instance", credential, {"base_url": credential["base_url"]})
        gid = gateway_db.create_group({"name": "Legacy group", "members": [
            {"account_id": old_id, "model_routes": {"shown-model": "native-fixture"}}
        ]})["id"]
        before = gateway_db.get_group(gid)["members"]
        added = self.create()
        self.assertEqual(added.status_code, 200, added.text)
        self.assertNotEqual(added.json()["account"]["id"], old_id)
        legacy = db.get_account_secret(old_id)
        self.assertEqual(legacy["app"], "oneapi")
        self.assertEqual(legacy["credential"], credential)
        self.assertEqual(gateway_db.get_group(gid)["members"], before)
        self.assertEqual(before[0]["model_routes"], {"shown-model": "native-fixture"})

    def test_viewer_can_submit_official_key_for_review_like_other_apps(self):
        self.user.update(role="viewer", permissions=["accounts:read"])
        from app import sharing
        with db.db() as c:
            c.execute("INSERT INTO users(id,username,password_hash,created_at,updated_at) VALUES(?, 'fixture','x','','')",(10,))
        sharing.save(dict(apps=['openai']),dict(role="superadmin"))
        self.secure.headers["x-hosting-consent"]="1"
        result = self.create()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn(KEY_A, result.text)
        submitted = db.list_accounts(applicant=self.user["id"])
        self.assertEqual(len(submitted), 1)
        self.assertTrue(submitted[0]["pending"])
        self.assertEqual(db.get_account_secret(submitted[0]["id"])["credential"]["api_key"], KEY_A)
        self.user.update(permissions=[])
        denied = self.create()
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(KEY_A, denied.text)


class OfficialCatalogue(unittest.TestCase):
    def call(self, payload, status=200):
        official = importlib.import_module("app.openai_provider")
        captured = []
        def upstream(req):
            captured.append((req.method, str(req.url), req.headers["authorization"]))
            return httpx.Response(status, json=payload)
        def fake_client(*args, **kwargs):
            return httpx.Client(transport=httpx.MockTransport(upstream), follow_redirects=False)
        with patch.object(official, "_sync_client", side_effect=fake_client):
            models = official.list_models({"api_key": KEY_A})
        self.assertEqual(captured, [("GET", "https://api.openai.com/v1/models", f"Bearer {KEY_A}")])
        return models

    def test_fixed_official_catalogue_and_deduplication(self):
        models = self.call({"object": "list", "data": [
            {"id": "mock-project-model", "object": "model"},
            {"id": "mock-project-model", "object": "model"},
            {"id": "mock-second-model", "object": "model"},
        ]})
        self.assertCountEqual([m["id"] for m in models], ["mock-project-model", "mock-second-model"])
        self.assertNotIn(KEY_A, str(models))

    def test_empty_project_directory_not_replaced_by_fallback_models(self):
        self.assertEqual(self.call({"object": "list", "data": []}), [])


if __name__ == "__main__":
    unittest.main()
