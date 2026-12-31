import base64
import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import chat, gateway_api as api, gateway_db, gateway_files, gateway_media as media
from app import gateway_protocols as proto, main, relay_keys
from test_gateway_regressions import Base

MODEL = "deepseek-flash"
DATA = b"\x00\x00\x00\x20ftypisom" + bytes(128)
RAW = base64.b64encode(DATA).decode()
VIDEO = "data:video/mp4;base64," + RAW
PART = {"type": "input_file", "file_data": VIDEO, "filename": "a.mp4"}


def user(parts):
    return {"role": "user", "content": parts}


class Protocols(unittest.TestCase):
    def test_clients_share_one_attachment_representation(self):
        chats = [{"type":"file","file":{"file_data":VIDEO}}, PART,
                 {"type":"video_url","video_url":{"url":VIDEO}},
                 {"type":"input_video_reference","url":VIDEO}]
        requests = [proto.parse_openai_chat(dict(model=MODEL,messages=[user([p])])) for p in chats]
        requests.extend([
            proto.parse_openai_responses(dict(model=MODEL, input=[PART])),
            proto.parse_plain_chat(dict(model=MODEL, input=[PART])),
            proto.parse_claude_messages(dict(model=MODEL, messages=[user([{
                "type":"document", "source":{"type":"base64","media_type":"video/mp4","data":RAW}}])])),
            proto.parse_gemini_generate(MODEL, {"contents":[{"parts":[
                {"inline_data":{"mime_type":"video/mp4","data":RAW}}]}]}),
        ])
        for req in requests:
            with self.subTest(protocol=req.protocol):
                self.assertEqual(media.required(req.messages), {"video"})
                for stream in (True, False):
                    self.assertEqual(req.to_openai_body(force_stream=stream)["messages"],
                                     [user([{"type":"video_url","video_url":{"url":VIDEO}}])])
                self.assertNotIn(RAW, json.dumps(api._messages_for_estimate(req.messages)))

    def test_media_errors_do_not_share_text_health_scope(self):
        def scope(value):
            return api._scope(proto.parse_openai_responses(dict(model=MODEL, input=value)))
        self.assertNotEqual(scope("plain"), scope(PART))
        self.assertEqual(scope([PART]), scope(PART))
        self.assertEqual(len(scope("plain")), 9)

    def test_nested_attachments_cannot_silently_disappear(self):
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_openai_responses(dict(model=MODEL, input=[{"role":"system","content":[PART]}]))
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_gemini_generate(MODEL, {
                "systemInstruction":{"parts":[{"inlineData":{"mimeType":"video/mp4","data":RAW}}]},
                "contents":[{"parts":[{"text":"hello"}]}]})
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_openai_responses(dict(model=MODEL,input=[
                {"type":"function_call_output","call_id":"1","output":[PART]}]))
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_claude_messages(dict(model=MODEL,messages=[
                user([{"type":"tool_result","tool_use_id":"1","content":[PART]}])]))
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_gemini_generate(MODEL, {"contents":[{"parts":[
                {"functionResponse":{"name":"f","response":{},"parts":[{"inlineData":{}}]}}]}]})
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_openai_chat(dict(model=MODEL,messages=[{"role":"tool","content":[PART]}]))
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_openai_responses_compact(dict(model=MODEL,input=[
                {"type":"input_image","image_url":"data:image/png;base64,AA=="}]))
        with self.assertRaises(media.UnsupportedMedia):
            proto.parse_openai_chat(dict(model=MODEL,messages=[user([{"type":"image_url","image_url":VIDEO}])]))

    def test_estimate_and_trace_do_not_count_or_store_media_bytes(self):
        parts = [{"type":t, "data":RAW} for t in media.TYPES]
        original = {"input":[user(parts)],"contents":[{"parts":[{"inlineData":{"data":RAW}}]}],
                    "model":MODEL,"prompt":"hello"}
        safe = media.trace_copy(original)
        self.assertNotIn(RAW, json.dumps(safe))
        self.assertIn(RAW, json.dumps(original))
        self.assertEqual(safe["prompt"], "hello")
        self.assertNotIn(RAW, json.dumps(api._messages_for_estimate(original["input"])))

    def test_two_keys_with_conflicting_formats(self):
        yes,no = [{"id":"a"},{"id":"b"}]
        positive, negative = chat._relay_model_rows({"data":[
            {"id":"x","architecture":{"input_modalities":["text","video"]}},
            {"id":"x","input_modalities":["text","image"]}]})
        rows, _, _ = relay_keys.merge_model_catalog([(yes,[positive]),(no,[negative])],[yes,no])
        self.assertTrue(rows[0]["supports_video"])
        req = proto.parse_openai_responses(dict(model=MODEL,input=[PART]))
        self.assertEqual(api._media_keys([negative,{},positive],req), [positive,{}])
        with self.assertRaises(api.router.GatewayError):
            api._media_keys([negative],req)
        self.assertEqual(media.available("newapi",rows[0]), {"image","video"})
        self.assertEqual(media.available("workbuddy",rows[0]), {"image"})
        self.assertFalse(media.available("zcode",rows[0]))
        self.assertEqual(media.declarations({"input_modalities":[]}), {})


class GatewayMedia(Base):
    def setUp(self):
        super().setUp()
        gateway_files.clear()
        self.addCleanup(gateway_files.clear)
        self.aid = self.make_account("newapi")
        self.gid, self.key, raw, self.info = self.make_group_key(self.aid, smart_adapt=True)
        self.client = TestClient(main.app, headers={"Authorization":"Bearer "+raw})
        self.addCleanup(self.client.close)
        self.model = self.models_cache[self.aid][1][0]
        self.model.update(supports_video=False,supports_images=True)

    def test_catalog_honors_explicit_negative_and_positive(self):
        for value in [False,True]:
            self.model["supports_video"] = value
            model = next(i for i in self.client.get("/v1/models").json()["data"] if i["id"]==MODEL)
            self.assertIn("image",model["input_modalities"])
            self.assertEqual("video" in model["input_modalities"],value)

    def test_confirmed_video_gets_bytes_in_both_modes(self):
        import httpx
        from unittest.mock import AsyncMock

        self.model["supports_video"] = True
        for stream in (False, True):
            sent = []

            def capture(request):
                sent.append(json.loads(request.content))
                if stream:
                    return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
                return httpx.Response(200, json={"choices":[{"message":{"content":"ok"}}]})

            routes = [{"base_url":"https://local.invalid", "key":"fixture", "supports_video":True}]
            client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
            try:
                with patch.object(api.router, "get_async_client", return_value=client), patch.object(
                        api, "_relay_route_candidates_async", AsyncMock(return_value=routes)), patch.object(
                        api, "_account_proxy", return_value=None):
                    resp = self.client.post("/v1/responses", json={"model":MODEL, "input":[user([
                        {"type":"input_text","text":"describe"}, PART])], "stream":stream})
                self.assertEqual(resp.status_code, 200, resp.text[:200])
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0]["messages"][-1]["content"][-1]["video_url"]["url"], VIDEO)
                self.assertIn("ok", resp.text)
            finally:
                import asyncio
                asyncio.run(client.aclose())

    def test_uploaded_file_and_inline_denials_are_logged_once(self):
        uploaded = self.client.post("/v1/files", files={"file":("clip.mp4",DATA,"video/mp4")},
                                    data={"purpose":"user_data"})
        self.assertEqual(uploaded.status_code,200,uploaded.text)
        fid = uploaded.json()["id"]
        ref = {"type":"input_file","file_id":fid}
        cases = [
            ("/v1/responses", {"input":[user([ref])]}),
            ("/v1/chat/completions", {"messages":[user([{"type":"file","file":{"file_id":fid}}])]}),
            ("/v1/chat", {"input":[ref]}),
            ("/v1/messages", {"messages":[user([{"type":"video","source":{"type":"file","file_id":fid}}])]}),
            ("/v1/responses/compact", {"input":[ref]}),
            ("/v1/responses", {"input":[{"type":"function_call_output","call_id":"f","output":[ref]}]}),
            ("/v1/responses", {"input":[PART]}),
        ]
        with patch.object(api, "_relay_route_candidates_async") as send:
            for path, body in cases:
                with self.subTest(path=path):
                    resp = self.client.post(path, json={"model":MODEL,**body})
                    self.assertEqual(resp.status_code,400,resp.text)
                    self.assertIn("unsupported_media",resp.text)
                    rows = [r for r in gateway_db.list_usage_logs(key_id=self.key["id"])
                            if r["request_id"] == resp.headers["X-Request-ID"]]
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["cost_od"],0)
                    self.assertNotIn(RAW,str(rows[0]))
            send.assert_not_called()
