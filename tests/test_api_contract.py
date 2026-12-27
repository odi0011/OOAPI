"""API contract tests: OpenAPI availability, additive error envelopes and gateway shapes."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_db, gateway_router, main, platform_db
from app.openapi_contract import CORE_PATHS, GATEWAY_SPECS


ROOT = Path(__file__).resolve().parents[1]


class BaseContractTest(unittest.TestCase):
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
            "gateway": {"enabled": True, "api_prefix": "/v1"},
        })
        self.password = "contract-pass-123"
        self.admin = auth.register_user("contract-admin", self.password)
        self.viewer = auth.register_user("contract-viewer", self.password)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def auth_headers(self, user):
        return {"authorization": "Bearer " + auth.create_session(user["id"])}

    def assert_error_envelope(self, response, status, code, detail_check):
        self.assertEqual(response.status_code, status, response.text)
        body = response.json()
        self.assertIn("detail", body, "legacy detail field must remain present")
        self.assertEqual(body["code"], code)
        self.assertIsInstance(body["message"], str)
        self.assertTrue(body["message"])
        self.assertIsInstance(body["request_id"], str)
        self.assertTrue(body["request_id"])
        self.assertEqual(response.headers.get("X-ODAI-Request-Id"), body["request_id"])
        detail_check(body["detail"])
        return body


class OpenApiContractTest(BaseContractTest):
    def test_openapi_generates_with_core_paths_tags_summaries_and_unique_operation_ids(self):
        schema = main.app.openapi()
        self.assertEqual(schema.get("openapi"), "3.1.0")
        paths = schema["paths"]
        for path, methods in CORE_PATHS.items():
            with self.subTest(path=path):
                self.assertIn(path, paths)
                for method in methods:
                    self.assertIn(method, paths[path])
                    op = paths[path][method]
                    self.assertTrue(op.get("tags"))
                    self.assertTrue(op.get("summary"))
                    self.assertTrue(op.get("operationId"))
        seen_ids = set()
        declared_tags = {item["name"] for item in schema["tags"]}
        for path, methods in paths.items():
            for method, op in methods.items():
                if not isinstance(op, dict) or method.startswith("x-"):
                    continue
                operation_id = op.get("operationId")
                self.assertTrue(operation_id, f"{method} {path} missing operationId")
                self.assertNotIn(operation_id, seen_ids, f"duplicate operationId {operation_id}")
                seen_ids.add(operation_id)
                self.assertTrue(set(op.get("tags") or []) <= declared_tags, f"{method} {path}")
                self.assertTrue(op.get("summary"), f"{method} {path} missing summary")

    def test_openapi_declares_internal_and_protocol_error_responses_with_examples(self):
        schema = main.app.openapi()
        components = schema["components"]["schemas"]
        for name in ("InternalErrorResponse", "OpenAIErrorResponse",
                     "ClaudeErrorResponse", "GeminiErrorResponse"):
            self.assertIn(name, components)
        # Core internal endpoints expose additive error responses and examples.
        for path, method in (
            ("/api/auth/login", "post"),
            ("/api/hosting/action", "post"),
            ("/api/my/keys", "post"),
            ("/api/notices", "get"),
            ("/api/redeem", "post"),
            ("/api/admin/redeem-codes", "get"),
            ("/api/overview", "get"),
        ):
            responses = schema["paths"][path][method]["responses"]
            for status in ("400", "422", "429"):
                self.assertIn(status, responses, (path, method, status))
            media = responses["422"]["content"]["application/json"]
            self.assertEqual(media["schema"]["$ref"], "#/components/schemas/InternalErrorResponse")
            example = media["example"]
            self.assertIn("detail", example)
            self.assertIn("code", example)
            self.assertIn("message", example)
            self.assertIn("request_id", example)
        for path, method in (
            ("/api/my/keys/{key_id}", "patch"),
            ("/api/hosting/{aid}/runs", "get"),
            ("/api/notices/read/{notice_id}", "post"),
        ):
            responses = schema["paths"][path][method]["responses"]
            self.assertIn("404", responses)
        # Gateway paths and protocol-specific examples mirror runtime shapes.
        for spec in GATEWAY_SPECS:
            op = schema["paths"][spec["path"]][spec["method"]]
            responses = op["responses"]
            for status in ("400", "401", "402", "403", "404", "413", "422", "429", "502", "503", "504"):
                self.assertIn(status, responses, (spec["path"], status))
            example = responses["401"]["content"]["application/json"]["example"]
            if spec["protocol"] == "claude":
                self.assertEqual(set(example), {"type", "error"})
                self.assertEqual(set(example["error"]), {"type", "message"})
                self.assertEqual(example["error"]["type"], "invalid_api_key")
            elif spec["protocol"] == "gemini":
                self.assertEqual(set(example), {"error"})
                self.assertEqual(set(example["error"]), {"code", "message", "status"})
                self.assertEqual(example["error"]["status"], "INVALID_API_KEY")
            else:
                self.assertEqual(set(example), {"error"})
                self.assertEqual(set(example["error"]), {"message", "type", "code"})
                self.assertEqual(example["error"]["code"], "invalid_api_key")

    def test_http_docs_and_openapi_are_disabled_for_unauthenticated_callers(self):
        schema = main.app.openapi()
        self.assertIsNone(main.app.docs_url)
        self.assertIsNone(main.app.redoc_url)
        self.assertIsNone(main.app.openapi_url)
        for path in ("/docs", "/redoc", "/openapi.json"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                body = response.json()
                self.assertNotIn("paths", body)
                self.assertNotIn("openapi", body)
                self.assertEqual(body["code"], "not_found")
                self.assertEqual(body["detail"], "请求的资源不存在")
                self.assertEqual(body["message"], "请求的资源不存在")
        # The authenticated schema is still generated for tooling/tests only.
        self.assertTrue(schema["paths"])


class InternalErrorContractTest(BaseContractTest):
    def test_401_keeps_detail_session_header_and_adds_stable_fields(self):
        response = self.client.get("/api/auth/sessions")
        body = self.assert_error_envelope(
            response, 401, "unauthorized", lambda detail: self.assertEqual(detail, "请先登录")
        )
        self.assertEqual(body["message"], "请先登录")
        self.assertEqual(response.headers.get("X-ODAI-Session"), "invalid")

    def test_403_permission_and_cross_origin_errors_keep_detail(self):
        response = self.client.get("/api/users", headers=self.auth_headers(self.viewer))
        body = self.assert_error_envelope(
            response, 403, "forbidden", lambda detail: self.assertEqual(detail, "无权执行此操作")
        )
        self.assertEqual(body["message"], "无权执行此操作")

        cross = self.client.post(
            "/api/redeem",
            json={"code": "x"},
            headers={"origin": "https://evil.example"},
        )
        cross_body = self.assert_error_envelope(
            cross, 403, "forbidden",
            lambda detail: self.assertEqual(detail, "请从当前控制台发起操作"),
        )
        self.assertEqual(cross_body["message"], "请从当前控制台发起操作")

    def test_404_error_keeps_legacy_detail_and_code_is_stable(self):
        headers = self.auth_headers(self.viewer)
        first = self.client.post("/api/notices/read/999999", headers=headers)
        body = self.assert_error_envelope(
            first, 404, "not_found", lambda detail: self.assertEqual(detail, "通知不存在")
        )
        self.assertEqual(body["message"], "通知不存在")
        second = self.client.post("/api/notices/read/999999", headers=headers)
        self.assertEqual(second.json()["code"], "not_found")
        self.assertNotEqual(second.json()["request_id"], body["request_id"])

    def test_422_validation_and_domain_shapes_are_preserved(self):
        response = self.client.post("/api/auth/login", json={})
        body = self.assert_error_envelope(
            response, 422, "validation_error",
            lambda detail: (
                self.assertIsInstance(detail, list),
                self.assertTrue(all({"loc", "type", "msg"} <= set(item) for item in detail)),
            ),
        )
        self.assertIn("Field required", body["message"])

        domain = self.client.post(
            "/api/hosting/action",
            json={"action": "withdraw", "ids": []},
            headers=self.auth_headers(self.viewer),
        )
        self.assert_error_envelope(
            domain, 422, "validation_error",
            lambda detail: self.assertEqual(detail, "请选择托管账户"),
        )

    def test_429_rate_limit_keeps_detail_and_retry_after(self):
        response = None
        for _ in range(9):
            response = self.client.post(
                "/api/auth/login",
                json={"username": "contract-rate-limit-target", "password": "wrong-password"},
            )
        self.assertEqual(response.status_code, 429, response.text)
        body = self.assert_error_envelope(
            response, 429, "rate_limited",
            lambda detail: self.assertTrue(isinstance(detail, str) and "操作过于频繁" in detail),
        )
        self.assertTrue(body["message"])
        retry_after = response.headers.get("Retry-After")
        self.assertIsNotNone(retry_after)
        self.assertGreater(int(retry_after), 0)

    def test_frontend_error_parser_compatibility_fields_exist(self):
        source = (ROOT / "frontend" / "src" / "api.js").read_text(encoding="utf-8")
        # api.js reads legacy detail string/array/object.message and detail.field.
        self.assertIn("body?.detail", source)
        self.assertIn("detail?.message", source)
        self.assertIn("data?.detail?.field", source)
        # Representative response bodies still carry the legacy detail shapes.
        unauthorized = self.client.get("/api/auth/sessions").json()
        self.assertIsInstance(unauthorized["detail"], str)
        validation = self.client.post("/api/auth/login", json={}).json()
        self.assertIsInstance(validation["detail"], list)
        self.assertTrue(all("msg" in item for item in validation["detail"]))
        role = self.client.get("/api/users", headers=self.auth_headers(self.viewer)).json()
        self.assertIsInstance(role["detail"], str)
        # Optional live parse check with the same helper consumed by the frontend.
        node = shutil.which("node")
        if node:
            api_js = (ROOT / "frontend" / "src" / "api.js").resolve().as_uri()
            script = (
                f"import {{ errorMessage }} from {json.dumps(api_js)};"
                "console.log(JSON.stringify(["
                "errorMessage({detail:'会话已过期'},401),"
                "errorMessage({detail:[{msg:'字段必填'}]},422),"
                "errorMessage({detail:{message:'无权访问'}},403)"
                "]));"
            )
            proc = subprocess.run(
                [node, "--input-type=module", "-e", script],
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                json.loads(proc.stdout),
                ["会话已过期", "字段必填", "无权访问"],
            )


class GatewayErrorContractTest(BaseContractTest):
    PROTOCOLS = (
        ("openai", "/v1/chat/completions"),
        ("openai_responses", "/v1/responses"),
        ("claude", "/v1/messages"),
        ("gemini", "/v1beta/models/gemini-test:generateContent"),
    )

    def assert_protocol_shape(self, response, protocol, status, code):
        self.assertEqual(response.status_code, status, response.text)
        body = response.json()
        message = body["error"]["message"]
        self.assertIsInstance(message, str)
        self.assertTrue(message)
        if protocol == "claude":
            self.assertEqual(set(body), {"type", "error"})
            self.assertEqual(body["type"], "error")
            self.assertEqual(set(body["error"]), {"type", "message"})
            self.assertEqual(body["error"]["type"], code)
        elif protocol == "gemini":
            self.assertEqual(set(body), {"error"})
            self.assertEqual(set(body["error"]), {"code", "message", "status"})
            self.assertEqual(body["error"]["code"], status)
            self.assertEqual(body["error"]["status"], code.upper())
        else:
            self.assertEqual(set(body), {"error"})
            self.assertEqual(set(body["error"]), {"message", "type", "code"})
            self.assertEqual(body["error"]["type"], code)
            self.assertEqual(body["error"]["code"], code)
        self.assertTrue(response.headers.get("X-ODAI-Request-Id"))
        return body

    def test_401_missing_key_shapes_for_all_four_protocols_and_plain(self):
        for protocol, path in self.PROTOCOLS + (("plain", "/v1/chat"),):
            with self.subTest(protocol=protocol):
                response = self.client.post(path, json={})
                self.assert_protocol_shape(response, protocol, 401, "invalid_api_key")

    def test_400_402_503_shapes_and_codes_follow_each_protocol(self):
        expectations = (
            (400, {"precheck": "return"}, "invalid_request_error"),
            (402, {
                "side_effect": gateway_router.GatewayError(
                    "余额不足", status_code=402, code="insufficient_balance"
                )
            }, "insufficient_quota"),
            (503, {
                "side_effect": gateway_router.GatewayError(
                    "网关暂停", status_code=503, code="gateway_disabled"
                )
            }, "service_unavailable"),
        )
        for status, patch_kwargs, code in expectations:
            for protocol, path in self.PROTOCOLS:
                with self.subTest(status=status, protocol=protocol):
                    patcher = patch.object(
                        gateway_router, "precheck_gateway_request", **patch_kwargs
                    )
                    with patcher:
                        if status == 400:
                            response = self.client.post(
                                path, content="{",
                                headers={"content-type": "application/json"},
                            )
                        else:
                            response = self.client.post(path, json={})
                    self.assert_protocol_shape(response, protocol, status, code)


if __name__ == "__main__":
    unittest.main()
