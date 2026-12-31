"""End-to-end compatibility of multimodal tool history, including parallel calls."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from app import gateway_api as api, gateway_db, main
from test_gateway_regressions import Base


MODEL = "deepseek-flash"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
URI = "data:image/png;base64," + PNG
IMAGE = {"type":"input_image", "image_url":URI, "detail":"high"}
CALL = {"type":"function_call", "name":"screen", "arguments":"{}", "call_id":"a"}
OUTPUT = {"type":"function_call_output", "call_id":"a",
          "output":[{"type":"input_text","text":"tool-text"},IMAGE]}
USER = {"role":"user", "content":"continue"}


class ToolMedia(Base):
    def setUp(self):
        super().setUp()
        self.aid = self.make_account("newapi")
        self.gid, self.key, raw, self.info = self.make_group_key(self.aid, smart_adapt=True)
        self.models_cache[self.aid][1][0].update(supports_images=True, supports_video=False)
        self.client = self._client(raw)
        self.sent = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.capture))
        self.addCleanup(lambda: asyncio.run(self.http.aclose()))
        self.enterContext(patch.object(api.router,"get_async_client",return_value=self.http))
        self.enterContext(patch.object(api, "_relay_route_candidates_async", AsyncMock(return_value=[
            {"base_url":"https://relay.invalid","key":"fixture","supports_images":True,"supports_video":False}])))
        self.enterContext(patch.object(api, "_account_proxy", return_value=None))

    def _client(self, raw):
        client = TestClient(main.app, headers={"Authorization":"Bearer "+raw, "User-Agent":"ZCode/1.0"})
        self.addCleanup(client.close)
        return client

    def capture(self, request):
        body = json.loads(request.content)
        self.sent.append(body)
        if body.get("stream"):
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices":[{"message":{"content":"ok"}}],
            "usage":{"prompt_tokens":23,"completion_tokens":3}})

    def check_success(self, path, body, stream=False):
        self.sent.clear()
        resp = self.client.post(path, json={"model":MODEL, **body, "stream":stream})
        self.assertEqual(resp.status_code, 200, resp.text[:250])
        self.assertIn("ok",resp.text)
        self.assertEqual(len(self.sent),1)
        messages = self.sent[0]["messages"]
        self.assertEqual(json.dumps(messages).count(URI),1)
        tools = [m for m in messages if m.get("role")=="tool"]
        self.assertEqual(tools[0]["tool_call_id"],"a")
        self.assertIn("tool-text",tools[0]["content"])
        self.assertNotIn(PNG,str(tools))
        self.assertNotIn("tool-text",str([m for m in messages if m["role"]=="user"]))
        rows = [r for r in gateway_db.list_usage_logs(key_id=self.key["id"])
                if r["request_id"]==resp.headers["X-Request-ID"]]
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["status_code"],200)
        self.assertNotIn(PNG,str(rows))
        self.assertIn("工具附件",str(rows[0]["price_snapshot"]))
        return messages

    def test_parallel_results_and_historical_input(self):
        second = {**CALL, "call_id":"b"}
        done = {"type":"function_call_output","call_id":"b","output":"other"}
        for stream in (False, True):
            messages = self.check_success("/v1/responses", {"input":[CALL,second,done,OUTPUT,USER]},stream)
            self.assertEqual([m["role"] for m in messages],["assistant","tool","tool","user","user"])
            self.assertEqual(messages[2]["content"],"other")
            self.assertEqual(messages[3]["content"][1]["image_url"]["detail"],"high")
            self.assertEqual(messages[-1],USER)

    def test_chat_and_claude(self):
        use = {"type":"tool_use","id":"a","name":"screen","input":{}}
        result = {"type":"tool_result","tool_use_id":"a","content":[
            {"type":"text","text":"tool-text"},
            {"type":"image","source":{"type":"base64","media_type":"image/png","data":PNG}}]}
        self.check_success("/v1/messages",{"max_tokens":100,"messages":[
            {"role":"assistant","content":[use]}, {"role":"user","content":[result]}]})
        call = {"role":"assistant","content":"","tool_calls":[
            {"id":"a","type":"function","function":{"name":"screen","arguments":"{}"}}]}
        tool = {"role":"tool","tool_call_id":"a","content":[{"type":"text","text":"tool-text"},
            {"type":"image_url","image_url":{"url":URI}}]}
        for path in ("/v1/chat/completions","/v1/chat"):
            with self.subTest(path):
                self.check_success(path,{"messages":[call,tool,USER]})

    def test_gemini(self):
        self.check_success("/v1/models/deepseek-flash:generateContent", {"contents":[
            {"role":"model", "parts":[{"functionCall":{"name":"screen","id":"a","args":{}}}]},
            {"role":"user", "parts":[{"functionResponse":{"name":"screen","id":"a",
                "response":{"detail":"tool-text"}, "parts":[{"inlineData":{"mimeType":"image/png","data":PNG}}]}}]}]})

    def test_file_ref_and_strict_mode(self):
        import base64
        upload = self.client.post("/v1/files",files={"file":("screen.png",base64.b64decode(PNG),"image/png")},
                                  data={"purpose":"user_data"})
        self.assertEqual(upload.status_code,200,upload.text[:128])
        ref = {"type":"input_file","file_id":upload.json()["id"]}
        self.check_success("/v1/responses",{"input":[CALL,{**OUTPUT,"output":[OUTPUT["output"][0],ref]}]})
        _,raw = gateway_db.create_gateway_key(self.uid,{"group_id":self.gid,"name":"strict","smart_adapt":False})
        self.sent.clear()
        strict = self._client(raw)
        for payload in (OUTPUT,{**OUTPUT,"output":[ref]}):
            r = strict.post("/v1/responses",json={"model":MODEL,"input":[CALL,payload]})
            self.assertIn(r.status_code,(400,404))
        self.assertEqual(self.sent,[])

    def test_tool_video_becomes_explicit_tool_error_only_when_no_route(self):
        video = "data:video/mp4;base64,AAAAGGZ0eXBpc29t"
        payload = {"model":MODEL, "input":[CALL,{**OUTPUT,"output":[OUTPUT["output"][0],
                   {"type":"input_file","file_data":video,"filename":"tool.mp4"}]},USER]}
        self.models_cache[self.aid][1][0]["supports_video"] = False
        result = self.client.post("/v1/responses",json=payload)
        self.assertEqual(result.status_code,200, result.text[:200])
        self.assertEqual(len(self.sent),1)
        msgs = self.sent[-1]["messages"]
        self.assertEqual([m["role"] for m in msgs],["assistant","tool","user"])
        self.assertIn("tool-text",msgs[1]["content"])
        self.assertIn("无法读取",msgs[1]["content"])
        self.assertNotIn(video,str(msgs))
        self.assertEqual(msgs[-1], USER)
        rows = gateway_db.list_usage_logs(key_id=self.key["id"])
        self.assertEqual(len(rows),1)
        self.assertIn("工具附件不可读",str(rows[0]["price_snapshot"]))
        self.assertNotIn(video,str(rows))
        self.sent.clear()
        result = self.client.post("/v1/responses",json={**payload,"input":[
            *payload["input"],{"type":"input_file","file_data":video,"filename":"user.mp4"}]})
        self.assertEqual(result.status_code,400)
        self.assertIn("unsupported_media",result.text)
        self.assertFalse(self.sent)

    def test_wb_image_tool_and_unsupported_options(self):
        from app import chat, wb_compat
        for app in sorted(chat.WB_APPS):
            aid = self.make_account(app)
            _,key,raw,_ = self.make_group_key(aid,smart_adapt=True)
            model = self.models_cache[aid][1][0]
            model.update(supports_tools=True,supports_images=True)
            client = self._client(raw)
            body = {"model":MODEL, "stream":True, "input":[CALL,OUTPUT,USER]}
            seen = []
            def send(account_id, native, messages, options):
                payload,_,_ = wb_compat.prepare_chat_payload(app,{},native,messages,options)
                seen.append(payload)
                yield {"type":"delta","text":"ok"}
                yield {"type":"usage","usage":{"prompt_tokens":25,"completion_tokens":2}}
            with patch.object(chat,"chat_stream_for_account_messages",side_effect=send):
                result = client.post("/v1/responses",json=body)
                self.assertEqual(result.status_code,200,result.text[:230])
                self.assertIn("ok",result.text)
                self.assertEqual(len(seen),1)
                self.assertEqual(str(seen).count(URI),1)
                model["supports_tools"] = False
                result = client.post("/v1/responses",json=body)
                self.assertEqual(result.status_code,400,result.text[:230])
                self.assertNotIn("unsupported_media",result.text)
                self.assertEqual(len(seen),1)

    def test_raw_tool_screenshot_and_mixed_history(self):
        video = {"type":"input_file","file_data":"data:video/mp4;base64,AAAAGGZ0eXBpc29t"}
        for raw in (PNG, "data:application/octet-stream;base64," + PNG):
            item = {"type":"input_file","file_data":raw,"filename":"screenshot.bin"}
            output = {**OUTPUT,"output":[OUTPUT["output"][0],item,video]}
            messages = self.check_success("/v1/responses", {"input":[CALL,output,USER]}, True)
            self.assertIn("无法读取",messages[1]["content"])
            self.assertNotIn("data:video",str(messages))

    def test_long_zcode_history_forwards_only_current_tool_media(self):
        from app import gateway_protocols as proto
        items = [{"role":"user","content":[IMAGE]}]
        for i in range(140):
            items.extend([{**CALL, "call_id":str(i)}, {**OUTPUT,"call_id":str(i)},
                          {"role":"assistant","content":"reviewed"}])
        items.append(USER)
        for active in (False,True):
            record = items + ([CALL,OUTPUT] if active else [])
            parsed = proto.parse_openai_responses({"model":MODEL,"input":record},adapt_media=True)
            parsed.adapt_steps = []
            proto.prepare_tools(parsed,preserve_unmatched=True)
            self.assertEqual(str(parsed.messages).count(URI), 1 + int(active))
            self.assertEqual([m["content"] for m in parsed.messages if m["role"]=="tool"][:140],
                             ["tool-text"]*140)
            self.assertEqual(parsed.adapt_steps[-1]["history_attachments"],140)
            self.assertEqual(parsed.adapt_steps[-1]["forwarded_attachments"],int(active))
            self.assertNotIn(PNG,str(parsed.adapt_steps))
            proto.validate_tools(parsed.messages)

    def test_oversized_tool_batch_is_bounded(self):
        from app import gateway_protocols as proto
        output = {**OUTPUT, "output":[OUTPUT["output"][0], *([IMAGE]*140)]}
        req = proto.parse_openai_responses({"model":MODEL,"input":[CALL,output]}, adapt_media=True)
        req.adapt_steps = []
        proto.prepare_tools(req,preserve_unmatched=True)
        self.assertEqual(str(req.messages).count(URI),4)
        self.assertIn("tool-text",req.messages[1]["content"])
        self.assertIn("136",req.messages[1]["content"])
        self.assertEqual(req.adapt_steps[-1]["forwarded_attachments"],4)
        self.assertEqual(req.adapt_steps[-1]["excess_attachments"],136)

    def test_zcode_responses(self):
        self.check_success("/v1/responses",{"input":[CALL,OUTPUT,USER]}, True)
