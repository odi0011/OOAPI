"""Public ODAI gateway end-to-end contracts, with two real ASGI endpoints and a fake upstream.

Provider HTTPX transports alone are replaced. Account storage, key authentication,
catalogue discovery, routing, reserve/settlement and downstream framing are real
code operating solely on a throwaway SQLite database. Network transports outside
the explicit mock are denied. No actual OpenAI credentials or requests.
"""
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import auth, chat, db, gateway_api, gateway_db, gateway_router, main, openai_provider, platform_db


NATIVE = "fixture-native-small"
PUBLIC = "fixture-public-alias"
SECRET = "sk-proj-odai-e2e-synthetic-only-A"
SECRET2 = "sk-proj-odai-e2e-synthetic-only-B"
TOOL = {"type": "function", "name": "lookup", "parameters": {"type": "object", "properties": {}}}
STANDARD_USAGE = {"input_tokens": 100, "output_tokens": 20, "input_tokens_details": {"cached_tokens": 40}}


def event(value):
    return ("data: " + json.dumps(value, separators=(",", ":")) + "\n\n").encode()


def read_sse(response):
    assert "text/event-stream" in response.headers.get("content-type", ""), response.text
    return [json.loads(line[len("data: "):]) for line in response.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"]


class Chunks(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        for i in range(0, len(self.content), 9):
            yield self.content[i:i+9]


class PublicOfficialGateway(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "app.db"))
        self.enterContext(patch.object(chat, "_models_cache", {}))
        self.enterContext(patch.object(gateway_api, "_sessions", {}))
        self.enterContext(patch.object(gateway_router, "health_tracker", gateway_router.HealthTracker()))
        self.enterContext(patch.dict(os.environ, {"ODAI_OPENAI_KEY_ENABLED": "1",
            "ODAI_OPENAI_CREDENTIAL_KEY": Fernet.generate_key().decode()}))
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("network disabled")))
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("network disabled")))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth":{"registration_enabled":True, "require_email_verification":False}})
        password = secrets.token_urlsafe()
        self.admin = auth.register_user("fixture-admin", password)
        self.user = auth.register_user("fixture-user", password)
        self.enterContext(patch.dict(main.app.dependency_overrides, {auth.get_current_user:lambda:self.admin}))
        self.client = TestClient(main.app, base_url="https://odai.test")
        self.addCleanup(self.client.close)
        self.wire, self.catalogue_reads = [], []
        self.project_models = {SECRET: [NATIVE], SECRET2: [NATIVE]}
        self.reply = None

        def models(request):
            self.assertEqual((request.method, str(request.url)), ("GET", "https://api.openai.com/v1/models"))
            bearer = request.headers["authorization"]
            self.catalogue_reads.append(bearer)
            ids = self.project_models[bearer.removeprefix("Bearer ")]
            return httpx.Response(200, json={"object": "list", "data": [{"id": mid, "object": "model"} for mid in ids]})
        def generate(request):
            self.wire.append((request.method, str(request.url), request.headers.get("authorization"), json.loads(request.content)))
            self.assertIsNotNone(self.reply, "case must supply generation response")
            return self.reply()
        self.enterContext(patch.object(openai_provider, "_sync_client", side_effect=lambda *_a,**_k:
            httpx.Client(transport=httpx.MockTransport(models))))
        self.enterContext(patch.object(openai_provider, "_async_client", side_effect=lambda *_a,**_k:
            httpx.AsyncClient(transport=httpx.MockTransport(generate))))
        self.aid = self.account("Official A", SECRET)
        gateway_db.upsert_model_price_override(NATIVE, {"input_per_m":10.0,"output_per_m":20.0,"cache_read_per_m":2.0})
        self.member = {"account_id": self.aid, "model_routes": {PUBLIC:NATIVE}}
        self.gid = gateway_db.create_group({"name":"Test upstream", "members":[self.member],"allowed_models":[PUBLIC]})["id"]
        self.uid = self.user["id"]
        self.key, self.raw = gateway_db.create_gateway_key(self.uid, {"group_id":self.gid,"name":"local-client"})
        platform_db.adjust_user_balance(self.uid, 10.0)

    def account(self, name, secret):
        saved=self.client.post("/api/accounts", json={"app":"openai","api_key":secret,"name":name})
        self.assertEqual(saved.status_code, 200, saved.text)
        aid=saved.json()["account"]["id"]
        platform_db.save_account_billing(aid, {"mode":"standard","sale_markup_pct":0.0})
        listed=self.client.get(f"/api/accounts/{aid}/models?refresh=true")
        self.assertEqual(listed.status_code,200,listed.text)
        self.assertIn(NATIVE,[m["id"] for m in listed.json()["models"]])
        return aid

    def post(self, path, payload):
        return self.client.post(path, headers={"Authorization":"Bearer "+self.raw}, json={"model":PUBLIC,**payload})

    def snapshot(self):
        with db.db() as c:
            wallet = c.execute("select balance_od from users where id=?", (self.uid,)).fetchone()[0]
            holds = c.execute("select count(*) from gateway_charge_holds").fetchone()[0]
            rows = [dict(r) for r in c.execute("select * from gateway_usage_logs where key_id=? order by id", (self.key["id"],))]
        return wallet, holds, rows

    def assert_upstream(self, path, keys=(SECRET,)):
        self.assertEqual(len(self.wire),1, self.wire)
        method,url,bearer,body=self.wire[0]
        self.assertEqual((method,url),("POST","https://api.openai.com/v1/"+path))
        self.assertIn(bearer,["Bearer "+key for key in keys])
        self.assertNotEqual(bearer,"Bearer "+self.raw)
        self.assertNotIn(self.raw,json.dumps(body))
        self.assertEqual(body["model"],NATIVE)

    def assert_once(self):
        wallet,holds,rows=self.snapshot()
        self.assertEqual((holds,len(rows)),(0,1))
        r=rows[0]
        self.assertEqual((r["status_code"],r["key_id"],r["user_id"],r["group_id"],r["account_id"]),
                         (200,self.key["id"],self.uid,self.gid,self.aid))
        self.assertEqual((r["native_app"],r["native_model"],r["model"]),("openai",NATIVE,PUBLIC))
        self.assertEqual((r["prompt_tokens"],r["completion_tokens"],r["cache_read_tokens"]),(100,20,40))
        expected=(60*10+40*2+20*20)/1_000_000
        self.assertAlmostEqual(r["upstream_cost_od"],expected,places=7)
        self.assertAlmostEqual(r["cost_od"],expected,places=7)
        self.assertAlmostEqual(wallet,10.0-expected,places=7)

    def test_chat_public_alias_secret_and_settlement(self):
        catalog=self.client.get("/v1/models",headers={"Authorization":"Bearer "+self.raw})
        self.assertEqual(catalog.status_code,200)
        self.assertIn(PUBLIC,[r["id"] for r in catalog.json()["data"]])
        self.assertNotIn(NATIVE,[r["id"] for r in catalog.json()["data"]])
        self.reply=lambda:httpx.Response(200,json={"id":"upstream-id","model":NATIVE,"object":"chat.completion",
            "choices":[{"index":0,"message":{"role":"assistant","content":"fixture answer"},"finish_reason":"stop"}],
            "usage":{"prompt_tokens":100,"completion_tokens":20,"prompt_tokens_details":{"cached_tokens":40}}})
        resp=self.post("/v1/chat/completions",{"messages":[{"role":"user","content":"hi"}],"max_completion_tokens":37})
        self.assertEqual(resp.status_code,200,resp.text)
        self.assertEqual(resp.json()["choices"][0]["message"]["content"],"fixture answer")
        self.assertEqual(resp.json()["model"],PUBLIC)
        self.assertNotIn(SECRET,resp.text)
        self.assert_upstream("chat/completions")
        self.assert_once()

    def test_responses_tool_only_is_a_real_charged_success(self):
        self.reply=lambda:httpx.Response(200,json={"id":"upstream_resp","object":"response","model":NATIVE,"status":"completed",
            "output":[{"type":"function_call","id":"item_1","call_id":"call_1","name":"lookup","arguments":"{}","status":"completed"}],
            "usage":STANDARD_USAGE})
        resp=self.post("/v1/responses",{"input":"hello","tools":[TOOL],"max_output_tokens":37})
        self.assertEqual(resp.status_code,200,resp.text)
        out=resp.json()
        self.assertEqual(out["model"],PUBLIC)
        self.assertEqual(out["status"],"completed")
        calls=[item for item in out["output"] if item["type"]=="function_call"]
        self.assertEqual([(i["name"],i["call_id"],json.loads(i["arguments"])) for i in calls],[("lookup","call_1",{})])
        self.assert_upstream("responses")
        self.assert_once()

    def test_exclusive_group_removes_existing_key_access_until_membership_is_restored(self):
        gateway_db.update_group(self.gid, {"visibility":"exclusive", "allowed_user_ids":[]})
        user = {**self.user, "permissions":["keys:manage"]}
        with patch.dict(main.app.dependency_overrides,{auth.get_current_user:lambda:user}):
            new_key=self.client.post("/api/my/keys",json={"name":"another","group_id":self.gid})
        self.assertIn(new_key.status_code,(400,403))
        self.assertNotIn("raw_key",new_key.json())
        forbidden=self.post("/v1/chat/completions",{"messages":[{"role":"user","content":"hi"}]})
        self.assertEqual(forbidden.status_code,401)  # inaccessible group is hidden at key lookup
        self.assertEqual(self.wire,[])
        wallet,holds,logs=self.snapshot()
        self.assertEqual((wallet,holds),(10.0,0))
        self.assertFalse(any(r["cost_od"] for r in logs))

        gateway_db.update_group(self.gid, {"allowed_user_ids":[self.uid]})
        restored=self.client.get("/v1/models",headers={"Authorization":"Bearer "+self.raw})
        self.assertEqual(restored.status_code,200,restored.text)
        self.assertIn(PUBLIC,[m["id"] for m in restored.json()["data"]])

    def test_key_rotation_refreshes_project_entitlements_on_next_gateway_request(self):
        new_alias, new_native = "fixture-public-new", "fixture-native-new"
        self.project_models[SECRET2] = [new_native]
        gateway_db.upsert_model_price_override(
            new_native, {"input_per_m": 10.0, "output_per_m": 20.0, "cache_read_per_m": 2.0}
        )
        gateway_db.update_group(self.gid, {
            "members": [{"account_id": self.aid, "model_routes": {PUBLIC: NATIVE, new_alias: new_native}}],
            "allowed_models": [PUBLIC, new_alias],
        })
        headers = {"Authorization": "Bearer " + self.raw}

        def public_models():
            res = self.client.get("/v1/models", headers=headers)
            self.assertEqual(res.status_code, 200, res.text)
            return [m["id"] for m in res.json()["data"]]

        self.assertEqual(public_models(), [PUBLIC])
        self.assertEqual(self.catalogue_reads, ["Bearer " + SECRET])
        changed = self.client.patch(f"/api/accounts/{self.aid}", json={"api_key": SECRET2})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertNotIn(SECRET2, changed.text)
        self.assertEqual(self.catalogue_reads, ["Bearer " + SECRET], "rotation itself must not call upstream")

        # No manual refresh or public models lookup after rotation before this request.
        old = self.post("/v1/responses", {"model": PUBLIC, "input": "old project"})
        self.assertEqual(old.status_code, 404, old.text)
        self.assertEqual(old.json()["error"]["code"], "model_not_found")
        self.assertEqual(self.catalogue_reads, ["Bearer " + SECRET, "Bearer " + SECRET2])
        self.assertEqual(self.wire, [])
        self.assertEqual(self.snapshot()[:2], (10.0, 0))
        self.assertEqual(public_models(), [new_alias])

        self.reply = lambda: httpx.Response(200, json={
            "id": "resp_new", "object": "response", "model": new_native, "status": "completed",
            "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "new project reply"},
            ]}], "usage": STANDARD_USAGE,
        })
        new = self.post("/v1/responses", {"model": new_alias, "input": "new project"})
        self.assertEqual(new.status_code, 200, new.text)
        self.assertEqual(new.json()["model"], new_alias)
        self.assertEqual(
            [(method, url, bearer, body["model"]) for method, url, bearer, body in self.wire],
            [("POST", "https://api.openai.com/v1/responses", "Bearer " + SECRET2, new_native)],
        )
        self.assertEqual(self.catalogue_reads, ["Bearer " + SECRET, "Bearer " + SECRET2])
        balance, holds, logs = self.snapshot()
        self.assertEqual((holds, [r["status_code"] for r in logs]), (0, [404, 200]))
        self.assertFalse(logs[0]["cost_od"])
        self.assertEqual((logs[1]["account_id"], logs[1]["native_model"]), (self.aid, new_native))
        self.assertAlmostEqual(logs[1]["cost_od"], 0.00108, places=7)
        self.assertAlmostEqual(balance, 10.0 - 0.00108, places=7)

    def test_streamed_chat_usage_tail_is_billed_once(self):
        def chunk(choices,**fields):
            return {"id":"chatcmpl-up","object":"chat.completion.chunk","model":NATIVE,"choices":choices,**fields}
        parts=(event(chunk([{"index":0,"delta":{"content":"fixture text"},"finish_reason":None}])) +
               event(chunk([{"index":0,"delta":{},"finish_reason":"stop"}])) +
               event(chunk([],usage={"prompt_tokens":100,"completion_tokens":20,"prompt_tokens_details":{"cached_tokens":40}})) +
               b"data: [DONE]\n\n")
        self.reply=lambda:httpx.Response(200,headers={"content-type":"text/event-stream"},stream=Chunks(parts))
        resp=self.post("/v1/chat/completions",{"messages":[{"role":"user","content":"hi"}],"stream":True})
        self.assertEqual(resp.status_code,200,resp.text)
        frames=read_sse(resp)
        text="".join(str(ch.get("delta",{}).get("content","")) for f in frames for ch in f.get("choices",[]))
        self.assertEqual(text,"fixture text")
        self.assertEqual(resp.text.count("data: [DONE]"),1)
        self.assert_upstream("chat/completions")
        self.assert_once()

    def test_streamed_zero_visible_length_cutoff_is_incomplete_not_transport_failure(self):
        limited={"id":"resp_up","object":"response","model":NATIVE,"status":"incomplete",
                 "incomplete_details":{"reason":"max_output_tokens"}, "output":[], "usage":STANDARD_USAGE}
        parts=event({"type":"response.incomplete","response":limited})
        self.reply=lambda:httpx.Response(200,headers={"content-type":"text/event-stream"},stream=Chunks(parts))
        resp=self.post("/v1/responses",{"input":"hello","stream":True})
        frames=read_sse(resp)
        self.assertEqual(resp.status_code,200,resp.text)
        self.assertEqual([f.get("type") for f in frames],["response.created","response.in_progress","response.incomplete"])
        self.assertEqual(frames[-1]["response"]["incomplete_details"]["reason"],"max_output_tokens")
        self.assert_upstream("responses")
        self.assert_once()

    def test_unavailable_model_never_generates_or_bills(self):
        resp=self.post("/v1/responses",{"model":"unassigned-public-model","input":"hello"})
        self.assertIn(resp.status_code,(400,403,404))
        self.assertEqual(self.wire,[])
        wallet,holds,rows=self.snapshot()
        self.assertEqual((wallet,holds),(10.0,0))
        self.assertFalse(any(r["cost_od"] for r in rows))

    def test_responses_cutoff_does_not_expose_truncated_callable_arguments(self):
        self.reply=lambda:httpx.Response(200,json={"object":"response","status":"incomplete",
             "incomplete_details":{"reason":"max_output_tokens"},
             "output":[{"type":"function_call","status":"incomplete","call_id":"call_partial",
                        "name":"lookup","arguments":'{"unfinished":'}]})
        resp=self.post("/v1/responses",{"input":"hi","tools":[TOOL]})
        self.assertEqual(resp.status_code,422,resp.text)
        self.assertIn("error",resp.json())
        self.assertNotIn("call_partial",resp.text)
        self.assert_upstream("responses")
        balance,holds,logs=self.snapshot()
        self.assertEqual((balance,holds),(10.0,0))
        self.assertEqual([r["status_code"] for r in logs],[422])

    def test_interrupted_stream_after_text_does_not_replay_on_second_account(self):
        other=self.account("Official B",SECRET2)
        gateway_db.update_group(self.gid,{"members":[self.member,{"account_id":other,"model_routes":{PUBLIC:NATIVE}}]})
        partial=(event({"type":"response.created","response":{"id":"upstream_id","status":"in_progress"}}) +
                 event({"type":"response.output_text.delta","output_index":0,"content_index":0,"delta":"first text"}) +
                 event({"type":"response.output_text.done","output_index":0,"content_index":0,"text":"first text"}))
        self.reply=lambda:httpx.Response(200,headers={"content-type":"text/event-stream"},stream=Chunks(partial))
        resp=self.post("/v1/responses",{"stream":True,"input":"hello"})
        self.assertEqual(resp.status_code,200)  # SSE may have started; inspect terminal and durable log.
        downstream=read_sse(resp)
        self.assertTrue(any(f.get("delta")=="first text" for f in downstream))
        self.assertFalse(any(f.get("type")=="response.completed" for f in downstream))
        self.assertTrue(any(f.get("error") or f.get("type") in ("error","response.failed") for f in downstream))
        self.assert_upstream("responses",(SECRET,SECRET2))
        balance,holds,logs=self.snapshot()
        self.assertEqual((balance,holds),(10.0,0))
        self.assertEqual(len(logs),1)
        self.assertGreaterEqual(logs[0]["status_code"],400)
        self.assertEqual(logs[0]["cost_od"],0)

    def budget_post(self, responses, stream, limit=None):
        path = "/v1/responses" if responses else "/v1/chat/completions"
        field = "max_output_tokens" if responses else "max_completion_tokens"
        payload = {"input": "hi"} if responses else {"messages": [{"role": "user", "content": "hi"}]}
        if limit is not None:
            payload[field] = limit
        return self.post(path, {**payload, "stream": stream})

    def budget_reply(self, responses, stream, usage_values):
        """Build a successful-looking upstream terminal, with complete or incomplete metering."""
        usage = {}
        if usage_values is not None:
            prompt, output, cached = usage_values
            if prompt is not None:
                usage["input_tokens" if responses else "prompt_tokens"] = prompt
            if output is not None:
                usage["output_tokens" if responses else "completion_tokens"] = output
            if cached is not None:
                usage["input_tokens_details" if responses else "prompt_tokens_details"] = {"cached_tokens": cached}
        if responses:
            terminal = {
                "id": "upstream_budget", "object": "response", "model": NATIVE, "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "hi"},
                ]}],
            }
            if usage_values is not None:
                terminal["usage"] = usage
            parts = (event({"type": "response.output_text.delta", "output_index": 0,
                            "content_index": 0, "delta": "hi"}) +
                     event({"type": "response.completed", "response": terminal}))
        else:
            terminal = {"id": "upstream_budget", "model": NATIVE, "object": "chat.completion",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                                     "finish_reason": "stop"}]}
            if usage_values is not None:
                terminal["usage"] = usage

            def chunk(choices, **extra):
                return event({"id": "upstream_budget", "object": "chat.completion.chunk",
                              "model": NATIVE, "choices": choices, **extra})

            parts = (chunk([{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]) +
                     chunk([{"index": 0, "delta": {}, "finish_reason": "stop"}]))
            if usage_values is not None:
                parts += chunk([], usage=usage)
            parts += b"data: [DONE]\n\n"
        if not stream:
            return httpx.Response(200, json=terminal)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Chunks(parts))

    def test_official_effective_cap_is_reserved_before_transport(self):
        actual_cost, calls = 0.000094, 0
        for responses in (False, True):
            for stream in (False, True):
                for asked, effective in ((None, 2048), (37, 37), (25000, 8192)):
                    with self.subTest(responses=responses, stream=stream, asked=asked):
                        self.wire.clear()
                        live_reserves = []

                        def reply():
                            with db.db() as conn:
                                live_reserves.extend(row["amount_od"] for row in conn.execute(
                                    "select amount_od from gateway_charge_holds where key_id=?", (self.key["id"],)
                                ))
                            return self.budget_reply(responses, stream, (5, 3, 2))

                        self.reply = reply
                        result = self.budget_post(responses, stream, asked)
                        self.assertEqual(result.status_code, 200, result.text)
                        self.assert_upstream("responses" if responses else "chat/completions")
                        field = "max_output_tokens" if responses else "max_completion_tokens"
                        wire = self.wire[0][3]
                        self.assertEqual(wire[field], effective)
                        self.assertNotIn("max_tokens", wire)
                        if stream:
                            frames = read_sse(result)
                            if responses:
                                self.assertEqual(frames[-1]["type"], "response.completed")
                            else:
                                self.assertIn("data: [DONE]", result.text)
                        calls += 1
                        balance, holds, logs = self.snapshot()
                        self.assertEqual((holds, len(logs)), (0, calls))
                        self.assertAlmostEqual(logs[-1]["cost_od"], actual_cost, places=8)
                        self.assertAlmostEqual(balance, 10.0 - calls * actual_cost, places=8)

                        # One top-level text turn, no tools: independently calculate the
                        # documented byte upper bound from the body accepted by the provider.
                        reserved_input = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()) + 128 + 16
                        amount = round((reserved_input * 10 + effective * 20) / 1_000_000, 8)
                        self.assertEqual(live_reserves, [amount])
                        audit = json.loads(logs[-1]["price_snapshot"])
                        plans = [step["official_budget"] for step in audit["route"]["steps"] if "official_budget" in step]
                        self.assertEqual(len(plans), 1)
                        self.assertEqual(plans[0]["requested_output_tokens"], asked)
                        self.assertEqual(plans[0]["effective_output_tokens"], effective)
                        self.assertEqual(plans[0]["reserved_input_tokens"], reserved_input)
                        self.assertEqual(plans[0]["reserved_od"], amount)

    def test_official_low_balance_rejects_before_generation_for_both_protocols(self):
        # Balance is positive but below the initial official default reservation.
        platform_db.adjust_user_balance(self.uid, 0.025 - 10.0)
        for responses in (False, True):
            for stream in (False, True):
                with self.subTest(responses=responses, stream=stream):
                    result = self.budget_post(responses, stream)
                    self.assertEqual(result.status_code, 402, result.text)
                    self.assertEqual(result.json()["error"]["code"], "official_reservation_rejected")
                    self.assertEqual(self.wire, [])
                    balance, holds, logs = self.snapshot()
                    self.assertAlmostEqual(balance, 0.025, places=8)
                    self.assertEqual(holds, 0)
                    self.assertFalse(any(row["cost_od"] for row in logs))
        self.assertTrue(self.catalogue_reads)
        self.assertEqual(set(self.catalogue_reads), {"Bearer " + SECRET})

    def test_official_missing_authoritative_usage_does_not_charge_or_replay(self):
        other = self.account("Official B", SECRET2)
        gateway_db.update_group(self.gid, {
            "members": [self.member, {"account_id": other, "model_routes": {PUBLIC: NATIVE}}],
        })
        calls = 0
        for responses in (False, True):
            for stream in (False, True):
                for meter, prompt_source in ((None, "not_reported"), ((5, None, 0), "reported")):
                    with self.subTest(responses=responses, stream=stream, meter=meter):
                        self.wire.clear()
                        self.reply = lambda: self.budget_reply(responses, stream, meter)
                        result = self.budget_post(responses, stream)
                        if stream:
                            self.assertEqual(result.status_code, 200, result.text)
                            frames = read_sse(result)
                            if responses:
                                self.assertEqual(frames[-1]["type"], "response.failed")
                                self.assertEqual(frames[-1]["response"]["error"]["code"], "official_usage_unavailable")
                                self.assertFalse(any(f.get("type") == "response.completed" for f in frames))
                            else:
                                self.assertIn("error", frames[-1])
                                self.assertEqual(frames[-1]["error"]["code"], "official_usage_unavailable")
                                self.assertNotIn("data: [DONE]", result.text)
                                self.assertFalse(any(ch.get("finish_reason") for f in frames for ch in f.get("choices", [])))
                        else:
                            self.assertEqual(result.status_code, 502, result.text)
                            self.assertEqual(result.json()["error"]["code"], "official_usage_unavailable")
                        self.assert_upstream("responses" if responses else "chat/completions", (SECRET, SECRET2))
                        calls += 1
                        balance, holds, logs = self.snapshot()
                        self.assertEqual((balance, holds, len(logs)), (10.0, 0, calls))
                        self.assertEqual((logs[-1]["status_code"], logs[-1]["cost_od"], logs[-1]["completion_tokens"]),
                                         (502, 0, 0))
                        audit = json.loads(logs[-1]["price_snapshot"])
                        self.assertEqual(audit["official_usage_state"], "unknown")
                        self.assertEqual(logs[-1]["prompt_tokens"], 5 if meter is not None else 0)
                        self.assertAlmostEqual(logs[-1]["upstream_cost_od"], 0.00005 if meter is not None else 0, places=8)
                        self.assertEqual(audit["usage_source"]["prompt_tokens"], prompt_source)
                        self.assertEqual(audit["usage_source"]["completion_tokens"], "not_reported")

    def test_official_reported_zero_is_a_measured_success_not_unknown(self):
        calls = 0
        for responses in (False, True):
            for stream in (False, True):
                with self.subTest(responses=responses, stream=stream):
                    self.wire.clear()
                    self.reply = lambda: self.budget_reply(responses, stream, (0, 0, 0))
                    result = self.budget_post(responses, stream)
                    self.assertEqual(result.status_code, 200, result.text)
                    if stream:
                        frames = read_sse(result)
                        if responses:
                            self.assertEqual(frames[-1]["type"], "response.completed")
                        else:
                            self.assertIn("data: [DONE]", result.text)
                    self.assert_upstream("responses" if responses else "chat/completions")
                    calls += 1
                    balance, holds, logs = self.snapshot()
                    self.assertEqual((balance, holds, len(logs)), (10.0, 0, calls))
                    row = logs[-1]
                    self.assertEqual((row["status_code"], row["cost_od"], row["upstream_cost_od"],
                                      row["prompt_tokens"], row["completion_tokens"], row["cache_read_tokens"]),
                                     (200, 0, 0, 0, 0, 0))
                    audit = json.loads(row["price_snapshot"])
                    self.assertEqual({audit["usage_source"][f] for f in (
                        "prompt_tokens", "completion_tokens", "cache_read_tokens"
                    )}, {"reported"})
