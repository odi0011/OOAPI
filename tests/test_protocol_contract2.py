"""Second-round protocol contract checks for gateway_protocols."""
import json
import unittest

from app import gateway_protocols as p


BASE_MESSAGES = [{"role": "user", "content": "hello"}]


def parse_sse(chunks):
    events = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line == "data: [DONE]":
                events.append("[DONE]")
            elif line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def gemini_body(**generation):
    return {
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        "generationConfig": generation,
    }


class ParameterPassthroughTest(unittest.TestCase):
    def test_openai_chat_parameters_reach_canonical_and_body(self):
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                "strict": True,
            },
        }
        req = p.parse_openai_chat({
            "model": "m", "messages": BASE_MESSAGES,
            "temperature": 0.3, "top_p": 0.8, "max_completion_tokens": 128,
            "stop": ["END"], "seed": 42, "response_format": response_format,
            "reasoning_effort": "high", "unknown_future_option": {"x": 1},
        })
        self.assertEqual((req.temperature, req.top_p, req.max_tokens), (0.3, 0.8, 128))
        self.assertEqual(req.stop, ["END"])
        self.assertEqual(req.seed, 42)
        self.assertEqual(req.response_format, response_format)
        self.assertEqual(req.reasoning_effort, "high")
        body = req.to_openai_body(force_stream=False)
        self.assertEqual(body["temperature"], 0.3)
        self.assertEqual(body["top_p"], 0.8)
        self.assertEqual(body["max_tokens"], 128)
        self.assertEqual(body["stop"], ["END"])
        self.assertEqual(body["seed"], 42)
        self.assertEqual(body["response_format"], response_format)
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertNotIn("unknown_future_option", body)

    def test_openai_chat_legacy_max_tokens_and_string_stop(self):
        req = p.parse_openai_chat({
            "model": "m", "messages": BASE_MESSAGES,
            "max_tokens": 64, "stop": "HALT", "response_format": {"type": "json_object"},
            "reasoning": {"effort": "medium"},
        })
        self.assertEqual(req.max_tokens, 64)
        self.assertEqual(req.stop, ["HALT"])
        self.assertEqual(req.response_format, {"type": "json_object"})
        self.assertEqual(req.reasoning_effort, "medium")
        body = req.to_openai_body(force_stream=False)
        self.assertEqual((body["max_tokens"], body["stop"]), (64, ["HALT"]))
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["reasoning_effort"], "medium")

    def test_openai_responses_parameters_reach_canonical_and_body(self):
        req = p.parse_openai_responses({
            "model": "m", "input": "hello",
            "temperature": 0.4, "top_p": 0.9, "max_output_tokens": 256,
            "seed": 7, "stop": ["DONE"],
            "text": {"format": {"type": "json_schema", "name": "answer",
                                "schema": {"type": "object"}, "strict": True}},
            "reasoning": {"effort": "high"},
            "unknown_future_option": True,
        })
        self.assertEqual((req.temperature, req.top_p, req.max_tokens), (0.4, 0.9, 256))
        self.assertEqual(req.seed, 7)
        self.assertEqual(req.stop, ["DONE"])
        self.assertEqual(req.response_format, {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": {"type": "object"}, "strict": True},
        })
        self.assertEqual(req.reasoning_effort, "high")
        body = req.to_openai_body(force_stream=False)
        for key in ("temperature", "top_p", "seed", "response_format", "reasoning_effort"):
            self.assertEqual(body[key], getattr(req, key))
        self.assertEqual(body["max_tokens"], 256)
        self.assertEqual(body["stop"], ["DONE"])
        self.assertNotIn("unknown_future_option", body)

    def test_openai_responses_max_tokens_alias_and_legacy_response_format(self):
        req = p.parse_openai_responses({
            "model": "m", "input": "hello", "max_tokens": 32,
            "response_format": {"type": "json_object"},
        })
        self.assertEqual(req.max_tokens, 32)
        self.assertEqual(req.response_format, {"type": "json_object"})
        body = req.to_openai_body(force_stream=False)
        self.assertEqual(body["max_tokens"], 32)
        self.assertEqual(body["response_format"], {"type": "json_object"})

    def test_claude_parameters_reach_canonical_and_body(self):
        req = p.parse_claude_messages({
            "model": "m", "messages": BASE_MESSAGES,
            "temperature": 0.6, "top_p": 0.7, "max_tokens": 300,
            "stop_sequences": ["END", "STOP"], "seed": 11,
            "response_format": {"type": "json_object"},
            "output_config": {"effort": "medium"},
            "unknown_future_option": "ignored",
        })
        self.assertEqual((req.temperature, req.top_p, req.max_tokens), (0.6, 0.7, 300))
        self.assertEqual(req.stop, ["END", "STOP"])
        self.assertEqual(req.seed, 11)
        self.assertEqual(req.response_format, {"type": "json_object"})
        self.assertEqual(req.reasoning_effort, "medium")
        body = req.to_openai_body(force_stream=False)
        self.assertEqual(body["temperature"], 0.6)
        self.assertEqual(body["top_p"], 0.7)
        self.assertEqual(body["max_tokens"], 300)
        self.assertEqual(body["stop"], ["END", "STOP"])
        self.assertEqual(body["seed"], 11)
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertNotIn("unknown_future_option", body)

    def test_gemini_parameters_reach_canonical_and_body(self):
        body = {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "generationConfig": {
                "temperature": 0.25, "topP": 0.75, "maxOutputTokens": 512,
                "stopSequences": ["END"], "seed": 99,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": "HIGH"},
            },
            "unknown_future_option": {"x": 1},
        }
        req = p.parse_gemini_generate("models/gemini-test", body)
        self.assertEqual(req.model, "gemini-test")
        self.assertEqual((req.temperature, req.top_p, req.max_tokens), (0.25, 0.75, 512))
        self.assertEqual(req.stop, ["END"])
        self.assertEqual(req.seed, 99)
        self.assertEqual(req.response_format, {"type": "json_object"})
        self.assertEqual(req.reasoning_effort, "high")
        out = req.to_openai_body(force_stream=False)
        self.assertEqual(out["temperature"], 0.25)
        self.assertEqual(out["top_p"], 0.75)
        self.assertEqual(out["max_tokens"], 512)
        self.assertEqual(out["stop"], ["END"])
        self.assertEqual(out["seed"], 99)
        self.assertEqual(out["response_format"], {"type": "json_object"})
        self.assertEqual(out["reasoning_effort"], "high")
        self.assertNotIn("unknown_future_option", out)

    def test_gemini_response_schema_maps_to_json_schema(self):
        req = p.parse_gemini_generate("m", gemini_body(
            responseMimeType="application/json",
            responseSchema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        ))
        self.assertEqual(req.response_format["type"], "json_schema")
        self.assertEqual(req.response_format["json_schema"]["schema"]["type"], "object")

    def test_invalid_parameter_types_are_rejected_without_crashing(self):
        cases = [
            ("openai temperature", p.parse_openai_chat,
             {"model": "m", "messages": BASE_MESSAGES, "temperature": "hot"}),
            ("openai top_p", p.parse_openai_chat,
             {"model": "m", "messages": BASE_MESSAGES, "top_p": "high"}),
            ("openai negative max_tokens", p.parse_openai_chat,
             {"model": "m", "messages": BASE_MESSAGES, "max_tokens": -1}),
            ("openai zero max_completion_tokens", p.parse_openai_chat,
             {"model": "m", "messages": BASE_MESSAGES, "max_completion_tokens": 0, "max_tokens": 10}),
            ("responses max_output_tokens", p.parse_openai_responses,
             {"model": "m", "input": "hello", "max_output_tokens": "64"}),
            ("claude max_tokens", p.parse_claude_messages,
             {"model": "m", "max_tokens": -5, "messages": BASE_MESSAGES}),
            ("claude stop_sequences", p.parse_claude_messages,
             {"model": "m", "messages": BASE_MESSAGES, "stop_sequences": [1]}),
            ("gemini temperature", p.parse_gemini_generate,
             ("m", gemini_body(temperature="warm"))),
            ("gemini maxOutputTokens", p.parse_gemini_generate,
             ("m", gemini_body(maxOutputTokens=-10))),
        ]
        for name, parser, raw in cases:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    parser(*raw) if isinstance(raw, tuple) else parser(raw)

    def test_invalid_response_format_is_rejected(self):
        for parser, raw in [
            (p.parse_openai_chat, {"model": "m", "messages": BASE_MESSAGES,
                                   "response_format": {"type": "json_schema"}}),
            (p.parse_openai_responses, {"model": "m", "input": "hello",
                                        "text": {"format": {"type": "xml"}}}),
        ]:
            with self.assertRaises(ValueError):
                parser(raw)


class ToolContractTest(unittest.TestCase):
    call = {"id": "call_1", "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"x"}'}}

    def test_four_protocol_tool_definitions_and_tool_choice(self):
        chat = p.parse_openai_chat({
            "model": "m", "messages": BASE_MESSAGES,
            "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {}}}],
            "tool_choice": {"type": "function", "name": "lookup"},
        })
        self.assertEqual(chat.tool_choice, {"type": "function", "function": {"name": "lookup"}})
        self.assertEqual(chat.to_openai_body()["tool_choice"], chat.tool_choice)
        with self.assertRaises(ValueError):
            p.parse_openai_chat({"model": "m", "messages": BASE_MESSAGES, "tool_choice": "bogus"})

        responses = p.parse_openai_responses({
            "model": "m", "input": "hello",
            "tools": [{"type": "function", "name": "lookup", "parameters": {}}],
            "tool_choice": {"type": "function", "name": "lookup"},
        })
        self.assertEqual(responses.tools[0]["function"]["name"], "lookup")
        self.assertEqual(responses.tool_choice, {"type": "function", "function": {"name": "lookup"}})

        claude = p.parse_claude_messages({
            "model": "m", "messages": BASE_MESSAGES,
            "tools": [{"name": "lookup", "description": "find", "input_schema": {"type": "object"}}],
            "tool_choice": {"type": "tool", "name": "lookup"},
        })
        self.assertEqual(claude.tools[0]["function"]["name"], "lookup")
        self.assertEqual(claude.tools[0]["function"]["parameters"], {"type": "object"})
        self.assertEqual(claude.tool_choice, {"type": "function", "function": {"name": "lookup"}})
        self.assertEqual(p.parse_claude_messages({
            "model": "m", "messages": BASE_MESSAGES, "tool_choice": {"type": "any"},
        }).tool_choice, "required")
        self.assertEqual(p.parse_claude_messages({
            "model": "m", "messages": BASE_MESSAGES, "tool_choice": {"type": "none"},
        }).tool_choice, "none")

        gemini = p.parse_gemini_generate("m", {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            "tools": [{"functionDeclarations": [
                {"name": "lookup", "description": "find", "parameters": {"type": "object"}},
            ]}],
            "toolConfig": {"functionCallingConfig": {
                "mode": "ANY", "allowedFunctionNames": ["lookup"],
            }},
        })
        self.assertEqual(gemini.tools[0]["function"]["name"], "lookup")
        self.assertEqual(gemini.tool_choice, {"type": "function", "function": {"name": "lookup"}})
        for mode, expected in (("AUTO", "auto"), ("NONE", "none"), ("ANY", "required")):
            with self.subTest(mode=mode):
                req = p.parse_gemini_generate("m", {
                    "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                    "toolConfig": {"functionCallingConfig": {"mode": mode}},
                })
                self.assertEqual(req.tool_choice, expected)

    def test_tool_calls_and_tool_results_roundtrip_messages(self):
        chat_req = p.parse_openai_chat({
            "model": "m", "messages": [
                {"role": "user", "content": "lookup"},
                {"role": "assistant", "content": "", "tool_calls": [self.call]},
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
            ],
        })
        p.validate_tools(chat_req.messages)
        self.assertEqual(chat_req.to_openai_body()["messages"][1]["tool_calls"][0]["id"], "call_1")

        responses_req = p.parse_openai_responses({
            "model": "m", "input": [
                {"role": "user", "content": "lookup"},
                {"role": "assistant", "content": "checking"},
                {"type": "function_call", "call_id": "call_1", "name": "lookup", "arguments": '{"q":"x"}'},
                {"type": "function_call_output", "call_id": "call_1", "output": "ok"},
            ],
        })
        p.validate_tools(responses_req.messages)
        assistant = next(m for m in responses_req.messages if m.get("role") == "assistant")
        self.assertIn("tool_calls", assistant)
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "lookup")
        self.assertEqual(assistant["tool_calls"][0]["function"]["arguments"], '{"q":"x"}')
        result = next(m for m in responses_req.messages if m.get("role") == "tool")
        self.assertEqual((result["tool_call_id"], result["content"]), ("call_1", "ok"))

        claude_req = p.parse_claude_messages({
            "model": "m", "max_tokens": 32, "messages": [
                {"role": "user", "content": "lookup"},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "checking"},
                    {"type": "tool_use", "id": "call_1", "name": "lookup", "input": {"q": "x"}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "call_1", "content": "ok"},
                    {"type": "text", "text": "continue"},
                ]},
            ],
        })
        p.validate_tools(claude_req.messages)
        assistant = next(m for m in claude_req.messages if m.get("role") == "assistant")
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "lookup")
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]), {"q": "x"})
        tool = next(m for m in claude_req.messages if m.get("role") == "tool")
        self.assertEqual((tool["tool_call_id"], tool["content"]), ("call_1", "ok"))

        formatted = p.format_claude_message("chatcmpl_x", "m", "", {}, tool_calls=[self.call])
        block = next(b for b in formatted["content"] if b["type"] == "tool_use")
        self.assertEqual((block["id"], block["name"], block["input"]), ("call_1", "lookup", {"q": "x"}))

        gemini_formatted = p.format_gemini_response(
            "m", "", {}, tool_calls=[self.call], finish_reason="tool_calls")
        part = gemini_formatted["candidates"][0]["content"]["parts"][0]
        self.assertEqual(part["functionCall"]["id"], "call_1")
        self.assertEqual(part["functionCall"]["name"], "lookup")
        self.assertEqual(part["functionCall"]["args"], {"q": "x"})
        gemini_req = p.parse_gemini_generate("m", {
            "contents": [
                {"role": "user", "parts": [{"text": "lookup"}]},
                gemini_formatted["candidates"][0]["content"],
                {"role": "user", "parts": [{"functionResponse": {
                    "id": "call_1", "name": "lookup", "response": {"ok": True}}}]},
            ],
        })
        p.validate_tools(gemini_req.messages)
        assistant = next(m for m in gemini_req.messages if m.get("role") == "assistant")
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "lookup")
        tool = next(m for m in gemini_req.messages if m.get("role") == "tool")
        self.assertEqual(tool["tool_call_id"], "call_1")

        responses_formatted = p.format_openai_responses(
            "chatcmpl_x", "m", "", {}, tool_calls=[self.call])
        item = responses_formatted["output"][0]
        self.assertEqual((item["type"], item["call_id"], item["name"], item["arguments"]),
                         ("function_call", "call_1", "lookup", '{"q":"x"}'))

    def test_merge_tool_deltas_concatenates_fragmented_arguments(self):
        calls = {}
        p.merge_tool_deltas(calls, [
            {"index": 0, "id": "call_1", "type": "function",
             "function": {"name": "lookup", "arguments": '{"q"'}},
            "not-a-fragment",
        ])
        p.merge_tool_deltas(calls, [
            {"index": 0, "function": {"arguments": ':"x"'}},
            {"index": -1, "function": {"arguments": "bad"}},
        ])
        p.merge_tool_deltas(calls, [
            {"index": 0, "function": {"name": "lookup", "arguments": "}"}},
            {"index": 1, "id": "call_2", "function": {"name": "other", "arguments": "{}"}},
        ])
        self.assertEqual(calls[0]["id"], "call_1")
        self.assertEqual(calls[0]["function"]["name"], "lookup")
        self.assertEqual(calls[0]["function"]["arguments"], '{"q":"x"}')
        self.assertEqual(calls[1]["id"], "call_2")
        self.assertEqual(calls[1]["function"]["arguments"], "{}")

    def test_malformed_tool_arguments_do_not_crash_formatters(self):
        bad = {"id": "call_1", "function": {"name": "lookup", "arguments": "{not-json"}}
        claude = p.format_claude_message("chatcmpl_x", "m", "", {}, tool_calls=[bad])
        self.assertEqual(claude["content"][0]["input"], {})
        gemini = p.format_gemini_response("m", "", {}, tool_calls=[bad])
        part = gemini["candidates"][0]["content"]["parts"][0]
        self.assertEqual(part["functionCall"]["args"], {})


class ImageContractTest(unittest.TestCase):
    def test_openai_chat_images_preserved(self):
        data_uri = "data:image/png;base64," + ("A" * 120_000)
        https = "https://example.invalid/picture.jpg"
        raw = p.parse_openai_chat({
            "model": "m",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "compare"},
                {"type": "image_url", "image_url": {"url": data_uri}},
                {"type": "image_url", "image_url": {"url": https}},
            ]}],
        })
        content = raw.messages[0]["content"]
        self.assertEqual(content[1]["image_url"]["url"], data_uri)
        self.assertEqual(content[2]["image_url"]["url"], https)
        self.assertEqual(raw.to_openai_body()["messages"][0]["content"][1]["image_url"]["url"], data_uri)

    def test_anthropic_base64_and_url_images_preserved(self):
        b64 = "B" * 120_000
        raw = p.parse_claude_messages({
            "model": "m", "max_tokens": 32,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "describe"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
                {"type": "image", "source": {"type": "url", "url": "https://example.invalid/a.png"}},
            ]}],
        })
        content = raw.messages[0]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0], {"type": "text", "text": "describe"})
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(content[1]["image_url"]["url"], "data:image/jpeg;base64," + b64)
        self.assertEqual(content[2]["image_url"]["url"], "https://example.invalid/a.png")

    def test_gemini_inline_and_file_data_images_preserved(self):
        b64 = "C" * 120_000
        raw = p.parse_gemini_generate("m", {
            "contents": [{"role": "user", "parts": [
                {"text": "describe"},
                {"inlineData": {"mimeType": "image/png", "data": b64}},
                {"fileData": {"mimeType": "image/jpeg",
                              "fileUri": "https://example.invalid/file.jpg"}},
            ]}],
        })
        content = raw.messages[0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "describe"})
        self.assertEqual(content[1], {"type": "image_url",
                                      "image_url": {"url": "data:image/png;base64," + b64}})
        self.assertEqual(content[2], {"type": "image_url",
                                      "image_url": {"url": "https://example.invalid/file.jpg"}})

    def test_gemini_snake_case_media_fields_preserved(self):
        raw = p.parse_gemini_generate("m", {
            "contents": [{"role": "user", "parts": [
                {"inline_data": {"mime_type": "image/webp", "data": "AAAA"}},
                {"file_data": {"mime_type": "image/png", "file_uri": "https://example.invalid/x.png"}},
            ]}],
        })
        content = raw.messages[0]["content"]
        self.assertEqual(content[0]["image_url"]["url"], "data:image/webp;base64,AAAA")
        self.assertEqual(content[1]["image_url"]["url"], "https://example.invalid/x.png")


class StreamContractTest(unittest.TestCase):
    call = {"id": "call_1", "function": {"name": "lookup", "arguments": '{"q":"x"}'}}

    def test_openai_stream_terminal_events_and_usage(self):
        for text, calls, expected_finish in [
            ("hello", None, "stop"),
            ("", None, "stop"),
            ("", [self.call], "tool_calls"),
        ]:
            with self.subTest(text=text, tool=bool(calls)):
                chunks = p.stream_start_chunks("openai", "chatcmpl_x", "m")
                if text:
                    chunks.append(p.stream_delta_chunk("openai", "chatcmpl_x", "m", text))
                chunks.extend(p.stream_end_chunks(
                    "openai", "chatcmpl_x", "m", text,
                    {"prompt_tokens": 5, "completion_tokens": 3}, 0,
                    tool_calls=calls, finish_reason="stop"))
                events = parse_sse(chunks)
                self.assertEqual(events[-1], "[DONE]")
                terminal = events[-2]
                self.assertEqual(terminal["choices"][0]["finish_reason"], expected_finish)
                self.assertEqual(terminal["usage"]["prompt_tokens"], 5)
                self.assertEqual(terminal["usage"]["completion_tokens"], 3)
                self.assertEqual(terminal["usage"]["total_tokens"], 8)

    def test_claude_stream_terminal_events_and_usage(self):
        for text, calls, expected_stop in [
            ("hello", None, "end_turn"),
            ("", None, "end_turn"),
            ("", [self.call], "tool_use"),
        ]:
            with self.subTest(text=text, tool=bool(calls)):
                chunks = p.stream_start_chunks("claude", "chatcmpl_x", "m", 5)
                if text:
                    chunks.append(p.stream_delta_chunk("claude", "chatcmpl_x", "m", text))
                chunks.extend(p.stream_end_chunks(
                    "claude", "chatcmpl_x", "m", text,
                    {"prompt_tokens": 5, "completion_tokens": 3}, 0,
                    tool_calls=calls, finish_reason="tool_calls" if calls else "stop"))
                events = parse_sse(chunks)
                self.assertEqual(events[0]["type"], "message_start")
                self.assertEqual(events[-1]["type"], "message_stop")
                self.assertEqual(events[-2]["type"], "message_delta")
                self.assertEqual(events[-2]["delta"]["stop_reason"], expected_stop)
                self.assertEqual(events[-2]["usage"]["output_tokens"], 3)
                self.assertEqual(events[-2]["usage"]["input_tokens"], 5)
                if calls:
                    starts = [e["content_block"] for e in events if e["type"] == "content_block_start"]
                    self.assertEqual([b["type"] for b in starts], ["tool_use"])

    def test_responses_stream_usage_and_pure_tool_terminal(self):
        req_id = "chatcmpl_resp"
        chunks = p.stream_start_chunks("openai_responses", req_id, "m")
        chunks.extend(p.stream_end_chunks(
            "openai_responses", req_id, "m", "",
            {"prompt_tokens": 6, "completion_tokens": 2}, 0,
            tool_calls=[self.call], finish_reason="tool_calls"))
        events = parse_sse(chunks)
        self.assertEqual(events[0]["type"], "response.created")
        self.assertEqual(events[1]["type"], "response.in_progress")
        self.assertEqual([e["sequence_number"] for e in events], list(range(len(events))))
        self.assertEqual(events[-1]["type"], "response.completed")
        response = events[-1]["response"]
        self.assertEqual(response["usage"]["input_tokens"], 6)
        self.assertEqual(response["usage"]["output_tokens"], 2)
        self.assertEqual(response["usage"]["total_tokens"], 8)
        self.assertEqual([item["type"] for item in response["output"]], ["function_call"])
        self.assertEqual(response["output"][0]["arguments"], '{"q":"x"}')

    def test_responses_empty_stream_still_completes(self):
        req_id = "chatcmpl_empty_resp"
        chunks = p.stream_start_chunks("openai_responses", req_id, "m")
        chunks.extend(p.stream_end_chunks(
            "openai_responses", req_id, "m", "", {"prompt_tokens": 2}, 0))
        events = parse_sse(chunks)
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output"], [])
        self.assertEqual([e["sequence_number"] for e in events], list(range(len(events))))

    def test_gemini_stream_finish_reason_and_usage_terminal(self):
        for text, calls, expected_finish in [
            ("hello", None, "STOP"),
            ("", None, "STOP"),
            ("", [self.call], "STOP"),
        ]:
            with self.subTest(text=text, tool=bool(calls)):
                chunks = p.stream_start_chunks("gemini", "x", "m")
                if text:
                    chunks.append(p.stream_delta_chunk("gemini", "x", "m", text))
                chunks.extend(p.stream_end_chunks(
                    "gemini", "x", "m", text,
                    {"prompt_tokens": 4, "completion_tokens": 2}, 0,
                    tool_calls=calls, finish_reason="stop"))
                events = parse_sse(chunks)
                self.assertTrue(events)
                terminal = events[-1]
                candidate = terminal["candidates"][0]
                self.assertEqual(candidate["finishReason"], expected_finish)
                self.assertEqual(terminal["usageMetadata"]["promptTokenCount"], 4)
                self.assertEqual(terminal["usageMetadata"]["candidatesTokenCount"], 2)
                self.assertEqual(terminal["usageMetadata"]["totalTokenCount"], 6)
                if calls:
                    self.assertIn("functionCall", candidate["content"]["parts"][0])

    def test_midstream_error_event_shapes(self):
        p.stream_start_chunks("openai_responses", "chatcmpl_fail", "m")
        event = parse_sse([p.response_failure("chatcmpl_fail", "m", "broken", code="bad_gateway")])[-1]
        self.assertEqual(event["type"], "response.failed")
        self.assertEqual(event["response"]["status"], "failed")
        self.assertEqual(event["response"]["error"], {"code": "bad_gateway", "message": "broken"})

        claude_error = p.format_protocol_error("claude", "broken", code="invalid_request_error")
        self.assertEqual(claude_error["type"], "error")
        self.assertEqual(claude_error["error"], {"type": "invalid_request_error", "message": "broken"})
        openai_error = p.format_protocol_error("openai", "broken", code="invalid_request_error")
        self.assertEqual(openai_error["error"],
                         {"message": "broken", "type": "invalid_request_error",
                          "code": "invalid_request_error"})
        gemini_error = p.format_protocol_error("gemini", "broken", status_code=429,
                                               code="rate_limit_exceeded")
        self.assertEqual(gemini_error["error"], {
            "code": 429, "message": "broken", "status": "RATE_LIMIT_EXCEEDED"})


class ErrorShapeContractTest(unittest.TestCase):
    def test_error_shapes_follow_each_protocol_envelope(self):
        openai = p.format_protocol_error("openai", "bad", status_code=400, code="invalid_request_error")
        self.assertEqual(set(openai), {"error"})
        self.assertEqual((openai["error"]["message"], openai["error"]["type"], openai["error"]["code"]),
                         ("bad", "invalid_request_error", "invalid_request_error"))
        responses = p.format_protocol_error("openai_responses", "bad", status_code=400,
                                            code="invalid_request_error")
        self.assertEqual(responses, openai)
        claude = p.format_protocol_error("claude", "bad", status_code=400, code="invalid_request_error")
        self.assertEqual(set(claude), {"type", "error"})
        self.assertEqual((claude["type"], claude["error"]["type"], claude["error"]["message"]),
                         ("error", "invalid_request_error", "bad"))
        gemini = p.format_protocol_error("gemini", "bad", status_code=400, code="invalid_argument")
        self.assertEqual(set(gemini), {"error"})
        self.assertEqual((gemini["error"]["code"], gemini["error"]["message"], gemini["error"]["status"]),
                         (400, "bad", "INVALID_ARGUMENT"))


if __name__ == "__main__":
    unittest.main()
