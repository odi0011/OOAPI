import base64
import json
import re
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from test_gateway_regressions import Base
from app import gateway_api, gateway_db, gateway_files, main

# Minimal valid 1x1 PNG bytes
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
# DeepSeek Harness stale-id retry regex from packages/llm/llm-deepseek/src/request-files.ts
_DSH_FILE_RE = re.compile(r"\bfile(?:[_ -]?(?:id|api|not[_ -]?found|deleted|expired))?", re.I)
_DSH_MISSING_RE = re.compile(
    r"(?:expired|not[_ -]?found|deleted|do(?:es)? not exist|not created under (?:this|your) account)", re.I
)


def _dsh_headers(raw_key: str) -> dict[str, str]:
    return {
        "Authorization": "Bearer " + raw_key,
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "files-api-2025-04-14",
        "User-Agent": "deepseek-harness/0.4.0-rc.1 (+https://github.com/deepseek-ai/deepseek-harness) dsh-profile/desktop",
    }


def _multipart(parts: list[tuple[str, str | None, str | None, bytes]], boundary: str = "----testboundary12345"):
    chunks: list[bytes] = []
    for name, filename, ctype, data in parts:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            disp += f'; filename="{filename}"'
        chunks.append((disp + "\r\n").encode("utf-8"))
        if ctype:
            chunks.append(f"Content-Type: {ctype}\r\n".encode("ascii"))
        chunks.append(b"\r\n")
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


class GatewayFilesTests(Base):
    def setUp(self):
        super().setUp()
        gateway_files.clear()
        self.addCleanup(gateway_files.clear)
        self.aid = self.make_account()
        _, self.key, self.raw, self.info = self.make_group_key(self.aid, smart_adapt=True)
        _, self.other_key, self.other_raw, _ = self.make_group_key(self.aid, smart_adapt=True)
        _, self.plain_key, self.plain_raw, _ = self.make_group_key(self.aid, smart_adapt=False)
        self.seen_requests = []

        async def fake_stream(aid, req):
            self.seen_requests.append(req)
            yield {"type": "delta", "text": "seen image"}
            yield {"type": "finish", "reason": "stop"}
            yield {"type": "usage", "usage": {"prompt_tokens": 15, "completion_tokens": 3}}

        self.enterContext(patch.object(gateway_api, "_stream_ide_bridge", fake_stream))

    def test_deepseek_harness_upload_list_retrieve_hydrate_and_delete(self):
        client = TestClient(main.app, headers=_dsh_headers(self.raw))
        ct, payload = _multipart([
            ("expires_after[anchor]", None, None, b"created_at"),
            ("expires_after[seconds]", None, None, b"86400"),
            ("file", "dsh-abc12345.png", "image/png", _PNG_1X1),
        ])
        up = client.post("/v1/files", content=payload, headers={"Content-Type": ct})
        self.assertEqual(up.status_code, 200, up.text)
        file_obj = up.json()
        # Exact fields validated by DeepSeek Harness files-api.ts parseFileObject
        self.assertTrue(file_obj["id"].startswith("file_"))
        self.assertEqual(file_obj["type"], "file")
        self.assertEqual(file_obj["mime_type"], "image/png")
        self.assertEqual(file_obj["size_bytes"], len(_PNG_1X1))
        self.assertEqual(file_obj["filename"], "dsh-abc12345.png")
        self.assertRegex(file_obj["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        fid = file_obj["id"]

        # Retrieve & list
        got = client.get(f"/v1/files/{fid}")
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["id"], fid)

        listed = client.get("/v1/files?limit=10")
        self.assertEqual(listed.status_code, 200, listed.text)
        page = listed.json()
        self.assertEqual(len(page["data"]), 1)
        self.assertEqual(page["first_id"], fid)
        self.assertEqual(page["last_id"], fid)
        self.assertFalse(page["has_more"])

        # Successful /v1/files should not spam gateway_usage_logs with 400s
        self.assertEqual(gateway_db.list_usage_logs(key_id=self.key["id"]), [])

        # Send Claude /v1/messages referencing file_id -> must hydrate into inline data URI
        msg_res = client.post(
            "/v1/messages",
            json={
                "model": "deepseek-flash",
                "max_tokens": 128,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "describe this screenshot"},
                            {"type": "image", "source": {"type": "file", "file_id": fid}},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(msg_res.status_code, 200, msg_res.text)
        self.assertEqual(len(self.seen_requests), 1)
        expected_uri = "data:image/png;base64," + base64.b64encode(_PNG_1X1).decode("ascii")
        user_msg = self.seen_requests[0].messages[-1]
        self.assertEqual(user_msg["role"], "user")
        img_parts = [p for p in user_msg["content"] if isinstance(p, dict) and p.get("type") == "image_url"]
        self.assertEqual(len(img_parts), 1)
        self.assertEqual(img_parts[0]["image_url"]["url"], expected_uri)
        # Native input also hydrated so native_stream never leaks synthetic file_id upstream
        native_src = self.seen_requests[0].native_input["messages"][0]["content"][1]["source"]
        self.assertEqual(native_src["type"], "base64")
        self.assertEqual(native_src["media_type"], "image/png")
        self.assertEqual(native_src["data"], base64.b64encode(_PNG_1X1).decode("ascii"))

        # Delete matches DeepSeek Harness files-api.ts delete wire contract
        deleted = client.delete(f"/v1/files/{fid}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {"id": fid, "type": "file_deleted"})

        # Subsequent reference returns 404 with stale-id detail recognized by DeepSeek Harness
        stale = client.post(
            "/v1/messages",
            json={
                "model": "deepseek-flash",
                "max_tokens": 128,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image", "source": {"type": "file", "file_id": fid}},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(stale.status_code, 404, stale.text)
        err = stale.json()["error"]
        detail = " ".join(str(err.get(k) or "") for k in ("code", "type", "message"))
        self.assertRegex(detail, _DSH_FILE_RE)
        self.assertRegex(detail, _DSH_MISSING_RE)

    def test_cross_key_isolation(self):
        c1 = TestClient(main.app, headers=_dsh_headers(self.raw))
        c2 = TestClient(main.app, headers=_dsh_headers(self.other_raw))
        ct, payload = _multipart([("file", "secret.png", "image/png", _PNG_1X1)])
        fid = c1.post("/v1/files", content=payload, headers={"Content-Type": ct}).json()["id"]

        # Key 2 cannot list, retrieve, delete, or hydrate Key 1's file
        self.assertEqual(c2.get("/v1/files").json()["data"], [])
        self.assertEqual(c2.get(f"/v1/files/{fid}").status_code, 404)
        self.assertEqual(c2.delete(f"/v1/files/{fid}").status_code, 404)
        res = c2.post(
            "/v1/messages",
            json={
                "model": "deepseek-flash",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "file", "file_id": fid}}]}],
            },
        )
        self.assertEqual(res.status_code, 404, res.text)
        # Key 1 still owns it
        self.assertEqual(c1.get(f"/v1/files/{fid}").status_code, 200)

    def test_openai_format_and_responses_and_chat_hydration(self):
        client = TestClient(main.app, headers={"Authorization": "Bearer " + self.raw})
        ct, payload = _multipart([
            ("purpose", None, None, b"user_data"),
            ("file", "shot.png", "application/octet-stream", _PNG_1X1),
        ])
        up = client.post("/v1/files", content=payload, headers={"Content-Type": ct})
        self.assertEqual(up.status_code, 200, up.text)
        body = up.json()
        self.assertEqual(body["object"], "file")
        self.assertEqual(body["bytes"], len(_PNG_1X1))
        self.assertEqual(body["purpose"], "user_data")
        fid = body["id"]

        # Hydrate in /v1/responses input_image
        resp = client.post(
            "/v1/responses",
            json={
                "model": "deepseek-flash",
                "input": [{"role": "user", "content": [{"type": "input_image", "file_id": fid}]}],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        expected_uri = "data:image/png;base64," + base64.b64encode(_PNG_1X1).decode("ascii")
        self.assertEqual(self.seen_requests[-1].messages[-1]["content"][0]["image_url"]["url"], expected_uri)

        # Hydrate text file in /v1/chat/completions
        ct2, payload2 = _multipart([("file", "notes.md", "text/markdown", b"# Hello\nworld")])
        tfid = client.post("/v1/files", content=payload2, headers={"Content-Type": ct2}).json()["id"]
        chat = client.post(
            "/v1/chat/completions",
            json={
                "model": "deepseek-flash",
                "messages": [{"role": "user", "content": [{"type": "file", "file": {"file_id": tfid}}]}],
            },
        )
        self.assertEqual(chat.status_code, 200, chat.text)
        self.assertIn("[File: notes.md]\n# Hello\nworld", self.seen_requests[-1].messages[-1]["content"][0]["text"])

        # OpenAI delete format
        deleted = client.delete(f"/v1/files/{fid}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json(), {"id": fid, "object": "file", "deleted": True})

    def test_smart_adapt_disabled_and_unsupported_post_return_404_not_invalid_json(self):
        plain = TestClient(main.app, headers=_dsh_headers(self.plain_raw))
        ct, payload = _multipart([("file", "a.png", "image/png", _PNG_1X1)])
        r = plain.post("/v1/files", content=payload, headers={"Content-Type": ct})
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["error"]["type"], "not_found")

        # Unknown POST endpoint with non-JSON body returns 404 not_found, NEVER 400 invalid_json
        smart = TestClient(main.app, headers={"Authorization": "Bearer " + self.raw})
        unknown = smart.post("/v1/batches", content=payload, headers={"Content-Type": ct})
        self.assertEqual(unknown.status_code, 404, unknown.text)
        self.assertEqual(unknown.json()["error"]["code"], "not_found")

    def test_invalid_multipart_and_ttl_expiry(self):
        client = TestClient(main.app, headers=_dsh_headers(self.raw))
        bad = client.post("/v1/files", content=b"not multipart", headers={"Content-Type": "application/json"})
        self.assertEqual(bad.status_code, 400, bad.text)

        ct_empty, payload_empty = _multipart([("file", "empty.png", "image/png", b"")])
        empty = client.post("/v1/files", content=payload_empty, headers={"Content-Type": ct_empty})
        self.assertEqual(empty.status_code, 400, empty.text)

        ct_bad_type, payload_bad_type = _multipart([("file", "a.exe", "application/x-msdownload", b"MZ\x90\x00")])
        bad_type = client.post("/v1/files", content=payload_bad_type, headers={"Content-Type": ct_bad_type})
        self.assertEqual(bad_type.status_code, 400, bad_type.text)

        # TTL expiry removes entry cleanly
        ct, payload = _multipart([("file", "exp.png", "image/png", _PNG_1X1)])
        fid = client.post("/v1/files", content=payload, headers={"Content-Type": ct}).json()["id"]
        with patch.object(gateway_files.time, "monotonic", return_value=time.monotonic() + 99999):
            self.assertEqual(client.get(f"/v1/files/{fid}").status_code, 404)
