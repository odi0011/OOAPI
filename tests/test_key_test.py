import os
import base64
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

from app import (
    auth,
    db,
    gateway_db,
    key_test,
    platform_db,
    pricing,
)


def _fake_request(ip: str = "127.0.0.1") -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "http_version": "1.1",
        "client": (ip, 12345),
        "headers": [(b"user-agent", b"Mozilla/5.0 ODAI-Test")],
    })


class KeyTestApiUnitTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_data_dir = db.DATA_DIR
        self._orig_db = db.DB_PATH
        db.DATA_DIR = Path(self.tmp.name)
        db.DB_PATH = Path(self.tmp.name) / "panel.db"
        db.init_db()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        pw = secrets.token_urlsafe(16)
        self.admin = auth.register_user("kt-admin", pw)
        self.user_a = auth.register_user("kt-alice", pw)
        self.user_b = auth.register_user("kt-bob", pw)
        self.aid = db.create_account("workbuddy", "secret-upstream-wb", {}, {})
        self.gid = gateway_db.create_group({
            "name": "mix-pool",
            "visibility": "public",
            "members": [{"account_id": self.aid}],
        })["id"]
        platform_db.adjust_user_balance(self.user_a["id"], 5.0)
        self.key_a, _ = gateway_db.create_gateway_key(
            self.user_a["id"],
            {"group_id": self.gid, "name": "alice-key", "allowed_models": ["deepseek-flash", "glm-5.3", "gpt-image-2"]},
        )
        self.key_b, _ = gateway_db.create_gateway_key(
            self.user_b["id"],
            {"group_id": self.gid, "name": "bob-key"},
        )

    def tearDown(self):
        db.DATA_DIR = self._orig_data_dir
        db.DB_PATH = self._orig_db
        self.tmp.cleanup()

    async def test_flash_variant_directory_and_permissions(self):
        from app import flash_variant as fv, gateway_api as api, gateway_router as router
        import json
        def lookup():
            return gateway_db.lookup_gateway_key_by_id(self.key_b["id"], user_id=self.user_b["id"])
        self.assertFalse(lookup()["flash_variant"])
        gateway_db.update_group(self.gid, {"flash_variant":True,"flash_style":"Concise", "allowed_models":[fv.BASE]})
        key = lookup()
        self.assertEqual(key["flash_style"], "Concise")
        catalog = {fv.BASE:dict(_native="deepseek-v4.1-flash",context_length=123456,max_output_tokens=64000)}
        with mock.patch.object(api.pricing,"member_catalog",return_value=catalog), mock.patch.object(api,"_prefetch_models",new=mock.AsyncMock()):
            async def ids(k):
                return {r["id"] for r in json.loads((await api._handle_models(k)).body)["data"]}
            self.assertEqual(await ids(key),{fv.ALIAS,fv.BASE})
            specs = {m["model_id"]:m for m in key_test.build_key_model_specs(key,warm=False)["models"]}
            self.assertEqual(specs[fv.ALIAS],dict(specs[fv.BASE],model_id=fv.ALIAS,name=fv.ALIAS))
            self.assertEqual(await ids(dict(key,allowed_models=[fv.BASE])),{fv.BASE})
            self.assertEqual(await ids(dict(key,allowed_models=[fv.ALIAS])),{fv.ALIAS})
            self.assertFalse(await ids(dict(key,group_allowed_models=["gpt-*"])))
            gateway_db.update_group(self.gid,{"flash_variant":False})
            self.assertEqual(await ids(lookup()),{fv.BASE})
        with self.assertRaises(router.GatewayError):
            fv.resolve(api.proto.CanonicalRequest("openai",fv.ALIAS,[]),lookup())

    def test_key_models_specs_respect_allowed_models_and_user_isolation(self):
        fake_catalog = {
            "deepseek-flash": {
                "id": "deepseek-flash", "name": "deepseek-flash", "_native": "deepseek-v4.1-flash",
                "context_length": 1000000, "max_output_tokens": 64000,
                "supports_images": True, "supports_tools": True, "supports_reasoning": True,
                "wb_reasoning": {"levels": ["low", "high", "max"], "default": "high", "switch": True},
            },
            "glm-5.3": {
                "id": "glm-5.3", "name": "glm-5.3", "_native": "glm-5.3",
                "context_length": 200000, "max_output_tokens": 65536,
                "supports_images": True, "supports_tools": True, "supports_reasoning": True,
                "wb_reasoning": {"levels": ["low", "high", "max"], "default": "max", "switch": False},
            },
            "gpt-image-2": {
                "id": "gpt-image-2", "name": "gpt-image-2", "_native": "gpt-image-2", "kind": "image",
            },
            "claude-sonnet-4-6": {
                "id": "claude-sonnet-4-6", "name": "claude-sonnet-4-6", "_native": "claude-sonnet-4-6",
                "context_length": 200000, "max_output_tokens": 64000,
            },
        }
        with mock.patch.object(pricing, "member_catalog", return_value=fake_catalog), \
             mock.patch.object(key_test, "_warm_group_for_key", return_value=None):
            res = key_test.api_key_models(self.key_a["id"], warm=False, user=self.user_a)

        self.assertTrue(res["has_image_models"])
        by_id = {m["model_id"]: m for m in res["models"]}
        self.assertEqual(set(by_id.keys()), {"deepseek-flash", "glm-5.3", "gpt-image-2"})
        self.assertNotIn("claude-sonnet-4-6", by_id)
        self.assertNotIn("secret-upstream-wb", str(res))

        ds = by_id["deepseek-flash"]
        self.assertEqual(ds["context_window"], 1000000)
        self.assertEqual(ds["max_output"], 64000)
        self.assertEqual(ds["reasoning"]["levels"], ["low", "high", "max"])
        self.assertTrue(ds["reasoning"]["can_disable"])
        self.assertTrue(ds["modalities"]["vision"])
        self.assertFalse(ds["modalities"]["pdf"])  # no advertised PDF-capable relay in this group
        self.assertTrue(ds["modalities"]["tools"])
        self.assertTrue(ds["modalities"]["compact"])

        glm = by_id["glm-5.3"]
        self.assertFalse(glm["reasoning"]["can_disable"])
        self.assertEqual(glm["reasoning"]["default"], "max")

        img = by_id["gpt-image-2"]
        self.assertEqual(img["kind"], "image")
        self.assertIn("1024x1024", img["image_params"]["sizes"])
        self.assertFalse(img["modalities"]["compact"])

        # User B cannot access User A's key
        with self.assertRaises(HTTPException) as ctx:
            key_test.api_key_models(self.key_a["id"], warm=False, user=self.user_b)
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_chat_and_compact_deduct_user_balance_and_enforce_effort(self):
        # User B has 0 balance -> rejected with 402
        with self.assertRaises(HTTPException) as ctx:
            await key_test.api_key_test_chat(
                _fake_request(), self.key_b["id"],
                {"model": "deepseek-flash", "prompt": "hi", "mode": "chat"},
                user=self.user_b,
            )
        self.assertEqual(ctx.exception.status_code, 402)

        # Invalid thinking disable on glm-5.3 -> rejected with 400
        with self.assertRaises(HTTPException) as ctx:
            await key_test.api_key_test_chat(
                _fake_request(), self.key_a["id"],
                {"model": "glm-5.3", "prompt": "hi", "mode": "chat", "thinking_disabled": True},
                user=self.user_a,
            )
        self.assertEqual(ctx.exception.status_code, 400)

        # Compact execution deducts real OD balance from user_a
        from fastapi.responses import JSONResponse
        from app import gateway_api

        async def _fake_nonstream(canonical, key_info, client_ip):
            key_info["_log_id"] = gateway_db.record_usage(
                user_id=key_info["user_id"], key_id=key_info["id"], group_id=key_info["group_id"],
                account_id=self.aid, model=canonical.model, native_model="deepseek-v4.1-flash",
                native_app="workbuddy", protocol=canonical.protocol, endpoint=canonical.endpoint,
                prompt_tokens=500, completion_tokens=100, cost_od=0.25, latency_ms=320, status_code=200,
                client_ip=client_ip,
            )
            return JSONResponse({"output": [{"type": "compaction", "encrypted_content": "abc123"}]})

        bal_before = platform_db.get_user_balance(self.user_a["id"])
        with mock.patch.object(gateway_api, "_execute_nonstream", side_effect=_fake_nonstream):
            res = await key_test.api_key_test_chat(
                _fake_request(), self.key_a["id"],
                {"model": "deepseek-flash", "prompt": "summarize this", "mode": "compact"},
                user=self.user_a,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "compact")
        self.assertAlmostEqual(res["cost_od"], 0.25, places=6)
        self.assertAlmostEqual(res["balance_od"], bal_before - 0.25, places=6)
        self.assertIn("压缩包", res["text"])

        # Streaming chat execution deducts real OD balance from user_a
        from fastapi.responses import StreamingResponse

        async def _fake_stream(canonical, key_info, client_ip):
            async def gen():
                yield 'data: {"choices":[{"delta":{"reasoning_content":"思考一下"}}]}\n\n'
                yield 'data: {"choices":[{"delta":{"content":"测试已连通"}}]}\n\n'
                key_info["_log_id"] = gateway_db.record_usage(
                    user_id=key_info["user_id"], key_id=key_info["id"], group_id=key_info["group_id"],
                    account_id=self.aid, model=canonical.model, native_model="deepseek-v4.1-flash",
                    native_app="workbuddy", protocol=canonical.protocol, endpoint=canonical.endpoint,
                    prompt_tokens=100, completion_tokens=50, cost_od=0.15, latency_ms=410, ttft_ms=120,
                    status_code=200, client_ip=client_ip,
                )
                yield "data: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")

        bal_before2 = platform_db.get_user_balance(self.user_a["id"])
        with mock.patch.object(gateway_api, "_execute_stream", side_effect=_fake_stream):
            sresp = await key_test.api_key_test_chat(
                _fake_request(), self.key_a["id"],
                {"model": "deepseek-flash", "prompt": "hello", "mode": "chat", "reasoning_effort": "high"},
                user=self.user_a,
            )
            chunks = [c async for c in sresp.body_iterator]
        joined = "".join(chunks)
        self.assertIn("思考一下", joined)
        self.assertIn("测试已连通", joined)
        self.assertIn('"cost_od": 0.15', joined)
        self.assertAlmostEqual(platform_db.get_user_balance(self.user_a["id"]), bal_before2 - 0.15, places=6)

    async def test_image_generation_deducts_user_balance(self):
        from app import image_gateway

        tiny_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"IEND\xaeB\x60\x82"
        b64_png = base64.b64encode(tiny_png).decode("ascii")

        def _fake_exec(body, key_info, endpoint, ip):
            gateway_db.record_usage(
                user_id=key_info["user_id"], key_id=key_info["id"], group_id=key_info["group_id"],
                account_id=self.aid, model=body["model"], native_model=body["model"],
                native_app="openai", protocol="openai_images", endpoint=endpoint,
                prompt_tokens=0, completion_tokens=0, cost_od=0.08, latency_ms=1200, status_code=200,
                client_ip=ip,
            )
            return {"created": 1700000000, "data": [{"b64_json": b64_png}]}

        bal_before = platform_db.get_user_balance(self.user_a["id"])
        with mock.patch.object(image_gateway, "execute", side_effect=_fake_exec):
            res = await key_test.api_key_test_image(
                _fake_request(), self.key_a["id"],
                {"model": "gpt-image-2", "prompt": "a blue cat", "size": "1024x1024", "quality": "low"},
                user=self.user_a,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["b64_json"], b64_png)
        self.assertAlmostEqual(res["cost_od"], 0.08, places=6)
        self.assertAlmostEqual(res["balance_od"], bal_before - 0.08, places=6)


if __name__ == "__main__":
    unittest.main()
