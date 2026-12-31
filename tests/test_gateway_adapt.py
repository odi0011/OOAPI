import asyncio
import json
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from test_gateway_regressions import Base
from app import main, gateway_api as gateway, gateway_db, gateway_protocols as proto


class Adaptation(Base):
    def setUp(self):
        super().setUp()
        _, self.key, raw, _ = self.make_group_key(self.make_account(), smart_adapt=True)
        self.client = TestClient(main.app, headers={"Authorization": "Bearer " + raw})

    def test_invalid_options_use_defaults_without_losing_input(self):
        seen = []

        async def respond(aid, request):
            seen.append(request)
            yield {"type": "delta", "text": "ok"}
            yield {"type": "finish", "reason": "stop"}
            yield {"type": "usage", "usage": {"prompt_tokens": 8, "completion_tokens": 1}}

        with patch.object(gateway, "_stream_ide_bridge", respond):
            for stream in (False, True):
                response = self.client.post("/v1/responses", json={
                    "model": "deepseek-flash", "input": "preserve this", "temperature": "wrong",
                    "top_p": 2, "seed": [], "reasoning": {"effort": "unexpected"},
                    "max_completion_tokens": 15, "stream": stream,
                })
                self.assertEqual(response.status_code, 200, response.text)
                sent = seen[-1]
                self.assertEqual(sent.messages[0]["content"], "preserve this")
                self.assertEqual((sent.temperature, sent.top_p, sent.seed, sent.max_tokens), (None, None, None, 15))
                self.assertNotIn("unexpected", str(sent.native_input))
                row = gateway_db.list_usage_logs(key_id=self.key["id"])[0]
                self.assertEqual(row["request_id"], response.headers["x-request-id"])
                self.assertIn("temperature", str(row["price_snapshot"]["route"]))
                self.assertNotIn("preserve this", str(row["price_snapshot"]["route"]))

    def test_off_and_invalid_budget_remain_strict(self):
        _, _, raw, _ = self.make_group_key(self.make_account(name="strict"), smart_adapt=False)
        data = {"model":"deepseek-flash", "input":"x", "temperature": -1}
        self.assertEqual(self.client.post("/v1/responses", json=data,
                         headers={"Authorization":"Bearer " + raw}).status_code, 400)
        self.assertEqual(self.client.post("/v1/responses", json={**data, "max_output_tokens":-1}).status_code, 400)

    def test_mp4_content_survives_conversion_or_rejects_before_dispatch(self):
        video = "data:video/mp4;base64,AAAAIGZ0eXBpc29t"
        payload = {"model":"deepseek-flash","input":[{"role":"user","content":[
            {"type":"input_text","text":"describe this"},
            {"type":"input_file","filename":"clip.mp4","file_data":video}]}]}
        for stream in (False, True):
            with patch.object(gateway, "_stream_ide_bridge") as send:
                result = self.client.post("/v1/responses", json={**payload, "stream":stream})
                send.assert_not_called()
            self.assertEqual(result.status_code, 400, result.text)
            self.assertIn("unsupported_media", result.text)
            row = gateway_db.list_usage_logs(key_id=self.key["id"])[0]
            self.assertEqual(row["request_id"], result.headers["x-request-id"])
            self.assertEqual((row["account_id"], row["cost_od"]), (None, 0))
            self.assertNotIn(video, str(row))
        responses = proto.parse_openai_responses(payload)
        gemini = proto.parse_gemini_generate("test", {"contents":[{"role":"user", "parts":[
            {"inlineData":{"mimeType":"video/mp4","data":video.split(",")[1]}}]}]})
        claude = proto.parse_claude_messages({"model":"test","messages":[{"role":"user","content":[
            {"type":"document","source":{"type":"base64","media_type":"video/mp4","data":video.split(",")[1]}}]}]})
        for req in (responses, gemini, claude):
            part = req.to_openai_body()["messages"][0]["content"][-1]
            self.assertEqual(part, {"type":"video_url","video_url":{"url":video}})
            self.assertNotIn("base64", str(gateway._messages_for_estimate(req.messages)))

    def test_only_optional_rejections_retried_once_before_output(self):
        import httpx
        async def exercise(stream, status, field, expected):
            sent = []
            def handle(request):
                sent.append(json.loads(request.content))
                if len(sent) == 1:
                    return httpx.Response(status, json={"error":{"param":field,
                        "message":"unsupported parameter"*30,"code":"unsupported_parameter"}})
                if stream:
                    return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
                return httpx.Response(200,json={"choices":[{"message":{"content":"ok"}}]})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                with patch.object(gateway.router,"get_async_client",return_value=client), patch.object(
                        gateway,"_relay_route_candidates_async",AsyncMock(return_value=[{"base_url":"https://local.invalid","key":"fixture"}])), patch.object(
                        gateway, "_account_proxy",return_value=None):
                    req = proto.parse_openai_chat({"model":"deepseek-flash","stream":stream,
                        "messages":[{"role":"user","content":"hello"}],"temperature":0.2,"top_p":0.7})
                    req.adapt_steps = []
                    args = ({"id": 1}, req, {}, 10)
                    try:
                        if stream:
                            _ = [event async for event in gateway._stream_relay(*args)]
                        else:
                            await gateway._call_relay_nonstream(*args)
                    except gateway.router.GatewayError:
                        if expected == 2:
                            raise
                    self.assertEqual(len(sent), expected)
                    if expected == 2:
                        self.assertEqual(sent[1], {k:v for k,v in sent[0].items() if k != field})
                        self.assertIn(field, str(req.adapt_steps))
        for stream in (False, True):
            for status, field, count in [(400,"temperature",2), (422,"top_p",2),
                                          (400,"tools",1),(403,"temperature",1),(429,"temperature",1)]:
                asyncio.run(exercise(stream,status,field,count))
