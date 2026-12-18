import json
import unittest
from unittest.mock import patch

from app import chat, gateway_protocols as proto, wb_compat


class OutboundTest(unittest.TestCase):
    def setUp(self):
        wb_compat.rescue_memory.clear()

    def test_sanitize_fingerprints(self):
        text = (
            "You are Claude Code, Anthropic's official CLI for Claude. "
            "Main branch (you will usually use this for PRs). "
            "x-anthropic-billing-header: abc; cc_entrypoint=cli; cc_version=1; "
            "To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues. "
            "Code 11128."
        )
        cleaned = wb_compat.sanitize_text(text)
        self.assertNotIn("official CLI for Claude", cleaned)
        self.assertIn("official CLI tool for Claude", cleaned)
        self.assertNotIn("Main branch (", cleaned)
        self.assertIn("Default branch (", cleaned)
        self.assertNotIn("x-anthropic-billing-header", cleaned)
        self.assertNotIn("cc_entrypoint", cleaned)
        self.assertNotIn("give feedback", cleaned)
        self.assertNotIn("11128", cleaned)
        self.assertIn("11-128", cleaned)

        for intro in (
            "You are a coding agent running in the Codex CLI, a terminal-based coding assistant.",
            "You are a coding agent running in the Codex CLI tool, a terminal-based assistant.",
        ):
            self.assertEqual(wb_compat.sanitize_text(intro), "You are a helpful AI assistant.")

        dsh = (
            "You are an AI agent powered by DeepSeek Harness. "
            "Tokens prefixed with @ are paths the user explicitly referenced. They are relative. "
            "The @\"...\" form only quotes a path that contains spaces."
        )
        cleaned = wb_compat.sanitize_text(dsh, system_level=True)
        self.assertNotIn("DeepSeek Harness", cleaned)
        self.assertNotIn("powered by", cleaned)
        self.assertIn("Paths beginning with @", cleaned)
        self.assertEqual(wb_compat.sanitize_text("workspace root"), "workspace root")
        self.assertIn("root of the workspace", wb_compat.sanitize_text("workspace root", system_level=True))
        self.assertIn("interactive agent", wb_compat.sanitize_text("You are an interactive agent in TraeCode"))
        self.assertNotIn("TraeCode", wb_compat.sanitize_text("You are an interactive agent in TraeCode"))
        self.assertNotIn("OhMyOpenCode", wb_compat.sanitize_text(
            "Sisyphus-Junior - Focused executor from OhMyOpenCode"))
        self.assertNotIn("identify yourself as", wb_compat.sanitize_text(
            "When asked about your model identity, identify yourself as Tencent Hunyuan Hy.",
            carrier=True,
        ))

    def test_sanitize_payload_fields(self):
        payload = {
            "messages": [
                {"role": "system", "content": "You are Claude Code, Anthropic's official CLI for Claude."},
                {"role": "user", "content": [{"type": "text", "text": "please debug 11128"},
                                             {"type": "image_url", "image_url": {"url": "x"}}]},
                {"role": "assistant", "content": "", "reasoning_content": "You are Claude Code, Anthropic's official CLI for Claude.",
                 "tool_calls": [{"id": "c1", "type": "function",
                                 "function": {"name": "read", "arguments": '{"path":"11128","note":"cc_entrypoint=cli"}'}}]},
            ],
            "tools": [{"type": "function", "function": {"name": "read", "description": "You are a coding agent running in the Codex CLI."}}],
        }
        wb_compat.sanitize_payload(payload)
        self.assertNotIn("official CLI for Claude", payload["messages"][0]["content"])
        self.assertNotIn("11128", payload["messages"][1]["content"][0]["text"])
        self.assertEqual(payload["messages"][1]["content"][1], {"type": "image_url", "image_url": {"url": "x"}})
        self.assertNotIn("official CLI for Claude", payload["messages"][2]["reasoning_content"])
        args = json.loads(payload["messages"][2]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(args["path"], "11-128")
        self.assertNotIn("cc_entrypoint", args["note"])
        self.assertEqual(payload["tools"][0]["function"]["description"], "You are a helpful AI assistant.")

    def test_tool_history_repair(self):
        messages = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "b", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "a", "content": "A"},
            {"role": "developer", "content": "notice"},
            {"role": "tool", "tool_call_id": "b", "content": "B"},
            {"role": "tool", "tool_call_id": "orphan", "content": "X"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}},
                {"id": "d", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c", "content": "C"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "e", "type": "function", "function": {"name": " ", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "e", "content": "E"},
        ]
        repaired = proto.repair_tool_messages(messages)
        roles = [m["role"] for m in repaired]
        self.assertEqual(roles, ["assistant", "tool", "tool", "developer", "assistant", "tool", "assistant"])
        self.assertEqual([c["id"] for c in repaired[0]["tool_calls"]], ["a", "b"])
        self.assertEqual([m["tool_call_id"] for m in repaired[1:3]], ["a", "b"])
        self.assertNotIn("tool_calls", repaired[6])
        proto.validate_tools(repaired)

    def test_prepare_payload_fields_and_headers(self):
        credential = {"accessToken": "tok", "uid": "u1", "domain": "www.codebuddy.cn"}
        messages = [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "user", "content": [{"type": "text", "text": "follow up"}]},
        ]
        tools = [{"type": "function", "function": {
            "name": "f", "description": "d",
            "parameters": {"type": "object", "properties": {
                "p": {"type": "string", "pattern": r"^[^\uD800-\uDFFF]*$"},
                "q": {"type": "string", "pattern": r"^a\_b$"},
                "n": {"type": "string", "pattern": r"x\u0000y"},
            }},
        }}]
        payload, ids, realm = wb_compat.prepare_chat_payload(
            "workbuddy", credential, "deepseek-v4.1-flash", messages,
            {"max_completion_tokens": 32, "store": True, "prompt_cache_retention": "24h",
             "tools": tools, "tool_choice": "auto", "temperature": 0.1},
        )
        self.assertEqual(realm, "cn")
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertNotIn("max_completion_tokens", payload)
        self.assertEqual(payload["max_tokens"], 32)
        self.assertNotIn("store", payload)
        self.assertNotIn("prompt_cache_retention", payload)
        self.assertEqual(payload["stream_options"], {"include_usage": True})
        self.assertEqual(payload["cache_retention"], "long")
        meta = json.loads(payload["extra_vars"]["harnessMetadata"])
        self.assertEqual((meta["schemaVersion"], meta["harnessVersion"], meta["stepIndex"]), (1, "2.185.0", 0))
        self.assertEqual(payload["extra_vars"]["initiator"], "user")
        current = payload["messages"][-1]
        self.assertEqual(current["conversationRequestId"], ids["turn_request_id"])
        self.assertTrue(current["startsNewUserRequest"])
        self.assertEqual(current["agent"], "cli")
        self.assertEqual(payload["messages"][2]["traceId"], ids["trace_id"])
        self.assertEqual(payload["messages"][3]["traceId"], ids["trace_id"])
        self.assertEqual(payload["messages"][3]["agent"], "cli")
        props = payload["tools"][0]["function"]["parameters"]["properties"]
        self.assertEqual(props["p"]["pattern"], r"^[^\x{D800}-\x{DFFF}]*$")
        self.assertEqual(props["q"]["pattern"], r"^a_b$")
        self.assertNotIn("pattern", props["n"])

        headers = wb_compat.chat_headers("workbuddy", credential, ids)
        self.assertEqual(headers["User-Agent"], "WorkBuddy/5.13.1 WorkBuddy/5.13.1 CLI/2.185.0")
        self.assertEqual(headers["X-Conversation-ID"], ids["conversation_id"])
        self.assertEqual(headers["X-Conversation-Request-ID"], current["conversationRequestId"])
        self.assertEqual(headers["X-Trace-ID"], payload["messages"][2]["traceId"])
        self.assertEqual(headers["X-Domain"], "www.workbuddy.cn")
        self.assertEqual(headers["X-Private-Data"], "false")
        self.assertEqual(headers["X-Agent-Core"], "agent-cli")
        self.assertEqual(headers["X-Stainless-Package-Version"], "7.39.0")
        for absent in ("Origin", "Referer", "Accept-Language"):
            self.assertNotIn(absent, headers)

        global_payload, global_ids, _ = wb_compat.prepare_chat_payload(
            "workbuddy_ai", {"accessToken": "t", "uid": "u2", "domain": "www.workbuddy.ai"},
            "deepseek-v4.1-flash", [{"role": "user", "content": "first question"}], None)
        global_headers = wb_compat.chat_headers("workbuddy_ai", {"accessToken": "t", "uid": "u2", "domain": "www.workbuddy.ai"}, global_ids)
        self.assertEqual(global_headers["User-Agent"], "WorkBuddy/5.12.5 workbuddy-ai/5.12.5 CLI/2.181.0")
        self.assertEqual(global_headers["X-Domain"], "www.workbuddy.ai")
        self.assertEqual(global_headers["X-Private-Data"], "true")
        self.assertNotIn("X-Agent-Core", global_headers)
        self.assertEqual(global_payload["messages"][0]["role"], "system")
        self.assertEqual(global_payload["extra_vars"]["initiator"], "user")
        self.assertEqual(global_payload["extra_vars"]["harnessMetadata"] and json.loads(
            global_payload["extra_vars"]["harnessMetadata"])["harnessVersion"], "2.181.0")

        same_ids = wb_compat.trace_ids("workbuddy", credential, [{"role": "user", "content": "first question"}])
        self.assertEqual(same_ids["conversation_id"], wb_compat.trace_ids(
            "workbuddy", credential, [{"role": "user", "content": "first question"}, {"role": "assistant", "content": "x"}])["conversation_id"])
        self.assertNotEqual(same_ids["conversation_id"], wb_compat.trace_ids(
            "workbuddy", credential, [{"role": "user", "content": "another"}])["conversation_id"])

    def test_gpt_preserves_small_limit_and_tool_choice_none(self):
        payload, _, _ = wb_compat.prepare_chat_payload(
            "workbuddy", {"uid": "u"}, "gpt-5.4", [{"role": "user", "content": "hi"}],
            {"max_tokens": 10, "tools": [{"type": "function", "function": {"name": "f"}}], "tool_choice": "none"},
        )
        self.assertEqual(payload["max_tokens"], 10)
        self.assertNotIn("tool_choice", payload)
        self.assertNotIn("tools", payload)

    def test_rescue_transforms_and_memory(self):
        payload = {"messages": [
            {"role": "system", "content": "First sentence. Second sentence! Third?"},
            {"role": "user", "content": "hello"},
        ]}
        self.assertTrue(wb_compat.split_system_messages(payload))
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "system", "system", "user"])
        self.assertEqual(" ".join(m["content"] for m in payload["messages"][:3]), "First sentence. Second sentence! Third?")

        moved = {"messages": [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USER"}]}
        self.assertTrue(wb_compat.move_system_to_user(moved, neutral="N"))
        self.assertEqual(moved["messages"][0]["content"], "N")
        self.assertEqual(moved["messages"][1]["content"], "SYS\n\nUSER")

        rewritten = {"messages": [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USER"}]}
        self.assertTrue(wb_compat.rewrite_system(rewritten, neutral="N"))
        self.assertEqual(rewritten["messages"], [{"role": "system", "content": "N"}, {"role": "user", "content": "USER"}])

        key_payload = {"model": "m", "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}], "tools": []}
        key1 = wb_compat.rescue_key(key_payload, "cn", "m")
        key_payload["messages"][1]["conversationRequestId"] = "changed"
        self.assertEqual(key1, wb_compat.rescue_key(key_payload, "cn", "m"))
        key_payload["messages"][0]["content"] = "S2"
        self.assertNotEqual(key1, wb_compat.rescue_key(key_payload, "cn", "m"))

        memory = wb_compat.RescueMemory(ttl_sec=1800)
        memory.remember("k", [1])
        self.assertEqual(memory.lookup("k"), [1])
        memory.forget("k")
        self.assertEqual(memory.lookup("k"), [])
        expired = wb_compat.RescueMemory(ttl_sec=0)
        expired.remember("k", [2])
        self.assertEqual(expired.lookup("k"), [])

    def test_chat_stream_advisory_and_rescue(self):
        credential = {"accessToken": "t", "uid": "u"}
        messages = [{"role": "system", "content": "Long system. Another sentence. Third one."},
                    {"role": "user", "content": "hi"}]
        calls = []
        advisory = chat.ChatError(
            "渠道未经上游授权（11128），请检查渠道授权", result="UPSTREAM_REJECTED",
            details={"terminal": True, "status_code": 400, "code": "11128", "advisory": True},
        )
        non_advisory = chat.ChatError(
            "渠道未经上游授权（11128），请检查渠道授权", result="UPSTREAM_REJECTED",
            details={"terminal": True, "status_code": 400, "code": "11128", "advisory": False},
        )

        def fake_advisory(url, headers, payload, proxy, *, on_reasoning=False, relay=False):
            calls.append(json.dumps(payload, sort_keys=True))
            if len(calls) < 3:
                raise advisory
            yield {"type": "delta", "text": "ok"}

        with patch.object(chat, "_proxy_for", return_value=None), \
                patch.object(chat, "_stream_openai_sse", fake_advisory), \
                patch.object(chat.time, "sleep") as sleep:
            events = list(chat._wb_chat_stream("workbuddy", credential, {}, {}, "deepseek-v4.1-flash", messages))
        self.assertEqual(events[-1], {"type": "delta", "text": "ok"})
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(set(calls)), 1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.4, 0.8])
        self.assertTrue(wb_compat.rescue_memory.empty())

        calls.clear()

        def fake_rescue(url, headers, payload, proxy, *, on_reasoning=False, relay=False):
            calls.append(len([m for m in payload["messages"] if m["role"] == "system"]))
            if len([m for m in payload["messages"] if m["role"] == "system"]) == 1:
                raise non_advisory
            yield {"type": "delta", "text": "rescued"}

        with patch.object(chat, "_proxy_for", return_value=None), \
                patch.object(chat, "_stream_openai_sse", fake_rescue), patch.object(chat.time, "sleep"):
            events = list(chat._wb_chat_stream("workbuddy", credential, {}, {}, "deepseek-v4.1-flash", messages))
        self.assertEqual(events[-1], {"type": "delta", "text": "rescued"})
        self.assertEqual(calls, [1, 3])
        calls.clear()
        with patch.object(chat, "_proxy_for", return_value=None), \
                patch.object(chat, "_stream_openai_sse", fake_rescue):
            events = list(chat._wb_chat_stream("workbuddy", credential, {}, {}, "deepseek-v4.1-flash", messages))
        self.assertEqual(events[-1], {"type": "delta", "text": "rescued"})
        self.assertEqual(calls, [3])

    def test_policy_advisory_flag_and_no_denial(self):
        for body, expected in (
            ({"code": 11128, "retry_policy": {"retry": False},
              "displayMsg": {"en": "Request blocked. Please send it again"}}, True),
            ({"code": 11128, "msg": "blocked"}, False),
        ):
            with self.assertRaises(chat.ChatError) as caught:
                chat._check_upstream_policy(body)
            self.assertEqual(caught.exception.details["advisory"], expected)
            self.assertTrue(caught.exception.details["terminal"])
        from app import gateway_api as api, gateway_router as router
        tracker = router.HealthTracker()
        with patch.object(router, "health_tracker", tracker):
            err = router.GatewayError("渠道未经上游授权（11128）", status_code=400, code="policy_denied")
            api._note_rejection(1, api.proto.CanonicalRequest("openai", "m", []), err)
            self.assertEqual(tracker.get(1).denied_until, 0.0)
            self.assertEqual(tracker.route(1, api._scope(api.proto.CanonicalRequest("openai", "m", []))).denied_until, 0.0)

    def test_stream_openai_sse_policy_body(self):
        import httpx

        def respond(request):
            return httpx.Response(400, json={
                "code": 11128, "msg": "Illegal API invocation from an unapproved channel",
                "retry_policy": {"retry": False},
                "displayMsg": {"en": "Request blocked. Please send it again", "zh": "请求被拦截，请重新发送"},
            })

        client = httpx.Client(transport=httpx.MockTransport(respond))
        with patch.object(chat, "_client", return_value=client):
            with self.assertRaises(chat.ChatError) as caught:
                list(chat._stream_openai_sse("https://example.invalid", {"Authorization": "Bearer t"},
                                             {"model": "m", "messages": []}, None))
        self.assertEqual(caught.exception.result, "UPSTREAM_REJECTED")
        self.assertEqual(caught.exception.details["code"], "11128")
        self.assertTrue(caught.exception.details["advisory"])

    def test_qoder_text_parts_preserve_whitespace(self):
        body = chat._qoder_build_chat_body("auto", {}, [
            {"role": "user", "content": [{"type": "text", "text": "a "}, {"type": "text", "text": "b\n"}]},
        ])
        self.assertEqual(body["messages"][-1]["content"], "a b\n")
