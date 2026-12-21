"""Provider-level native protocol checks using only in-memory HTTPX responses."""
import asyncio
from contextlib import contextmanager
import importlib
import json
import unittest
from unittest.mock import patch

import httpx
from app import gateway_protocols as proto, usage


KEY = "sk-proj-odai-regression-fixture-only-1234"
MODEL = "fixture-project-model"


def request_for(protocol, stream=False):
    if protocol == "responses":
        raw = {"model": MODEL, "input": "hello", "max_output_tokens": 37, "stream": stream}
        req = proto.parse_openai_responses(raw)
    else:
        raw = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}],
               "max_completion_tokens": 37, "stream": stream}
        req = proto.parse_openai_chat(raw)
    req.native_input = raw
    return req


def sse(event):
    return ("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8")


class WireChunks(httpx.AsyncByteStream):
    """Emit uneven chunks, including boundaries inside JSON lines and UTF-8 text."""
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        for i in range(0, len(self.data), 5):
            yield self.data[i:i + 5]


class OfficialProtocol(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.official = importlib.import_module("app.openai_provider")
        self.credential = {"api_key": KEY}
        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("unexpected internet")))

    @contextmanager
    def wire(self, response_factory):
        requests = []
        def respond(req):
            self.assertEqual(req.method, "POST")
            self.assertEqual(req.url.scheme, "https")
            self.assertEqual(req.url.host, "api.openai.com")
            self.assertEqual(req.headers["authorization"], "Bearer " + KEY)
            requests.append((req.url.path, json.loads(req.content)))
            return response_factory()
        def make_client(*a, **kw):
            return httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=False)
        with patch.object(self.official, "_async_client", side_effect=make_client):
            yield requests

    def stream_wire(self, buf):
        return self.wire(lambda: httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                                stream=WireChunks(buf)))

    async def test_chat_text_uses_native_generation_limit_and_cached_subset(self):
        body = {"id": "chatcmpl-fixture", "model": MODEL, "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "sample"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                          "prompt_tokens_details": {"cached_tokens": 40}}}
        with self.wire(lambda: httpx.Response(200, json=body)) as seen:
            text, calls, finish, counts, _ = await self.official.complete(request_for("chat"), self.credential, 4.0)
        self.assertEqual(len(seen), 1)
        path, sent = seen[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(sent["max_completion_tokens"], 37)
        self.assertNotIn("max_tokens", sent)
        self.assertEqual(text, "sample")
        self.assertFalse(calls)
        self.assertEqual(finish, "stop")
        normalized = usage.extract(counts)
        self.assertEqual([normalized[k] for k in ("prompt_tokens", "completion_tokens", "cache_read_tokens")],
                         [100, 20, 40])

    async def test_native_responses_tool_only_is_success(self):
        body = {"id": "resp_fixture", "object": "response", "model": MODEL, "status": "completed",
                "output": [{"type": "function_call", "id": "fc_1", "call_id": "call_1",
                            "name": "lookup", "arguments": '{"city":"Oslo"}', "status": "completed"}],
                "usage": {"input_tokens": 10, "output_tokens": 4}}
        with self.wire(lambda: httpx.Response(200, json=body)) as seen:
            text, calls, finish, _, _ = await self.official.complete(request_for("responses"), self.credential, 4.0)
        self.assertEqual(len(seen), 1)
        path, sent = seen[0]
        self.assertEqual(path, "/v1/responses")
        self.assertEqual(sent["max_output_tokens"], 37)
        self.assertEqual(sent["input"], "hello")
        self.assertFalse(text)
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(calls[0]["id"], "call_1")
        self.assertEqual(calls[0]["function"]["name"], "lookup")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"city": "Oslo"})

    async def test_chat_usage_only_tail_is_not_an_empty_result(self):
        def chunk(choices, **fields):
            return {"id": "chatcmpl_fixture", "object": "chat.completion.chunk", "model": MODEL,
                    "choices": choices, **fields}
        buf = (sse(chunk([{"index": 0, "delta": {"content": "café"}, "finish_reason": None}])) +
               sse(chunk([{"index": 0, "delta": {}, "finish_reason": "stop"}])) +
               sse(chunk([], usage={"prompt_tokens": 10, "completion_tokens": 3})) +
               b"data: [DONE]\n\n")
        with self.stream_wire(buf) as seen:
            events = [ev async for ev in self.official.stream(request_for("chat", True), self.credential, 4.0)]
        self.assertEqual(len(seen), 1)
        self.assertEqual("".join(ev.get("text", "") for ev in events if ev["type"] == "delta"), "café")
        self.assertTrue(any(usage.extract(ev.get("usage"))["completion_tokens"] == 3 for ev in events if ev["type"] == "usage"))

    async def test_responses_text_done_without_terminal_is_interrupted(self):
        buf = (sse({"type": "response.created", "response": {"id": "resp_fixture", "status": "in_progress"}}) +
               sse({"type": "response.output_text.delta", "output_index": 0, "item_id": "msg_fixture",
                    "content_index": 0, "delta": "partial"}) +
               sse({"type": "response.output_text.done", "output_index": 0, "item_id": "msg_fixture",
                    "content_index": 0, "text": "partial"}))
        with self.stream_wire(buf) as seen:
            with self.assertRaises(self.official.OpenAIError):
                async for _ in self.official.stream(request_for("responses", True), self.credential, 4.0):
                    pass
        self.assertEqual(len(seen), 1, "a partial upstream must never be replayed at provider level")

    async def test_honest_output_limit_is_distinct_from_transport_interruption(self):
        for partial in ("", "short partial"):
            with self.subTest(partial=bool(partial)):
                result = {"id": "resp_partial", "object": "response", "status": "incomplete",
                          "incomplete_details": {"reason": "max_output_tokens"},
                          "output": ([{"type": "message", "content": [{"type": "output_text", "text": partial}]}]
                                     if partial else []), "usage": {"input_tokens": 10, "output_tokens": 9}}
                with self.wire(lambda: httpx.Response(200, json=result)):
                    text, calls, finish, _, _ = await self.official.complete(request_for("responses"), self.credential, 4)
                self.assertEqual((text, finish), (partial, "length"))
                self.assertFalse(calls)
                with self.stream_wire(sse({"type": "response.incomplete", "response": result})):
                    events = [e async for e in self.official.stream(request_for("responses", True), self.credential, 4)]
                self.assertTrue(any(e.get("reason") == "length" for e in events if e["type"] == "finish"),
                                f"incomplete response must retain its length reason: {events!r}")

    async def test_incomplete_function_arguments_are_not_delivered_as_a_callable_tool(self):
        partial_call = {"id": "resp_partial", "object": "response", "status": "incomplete",
                        "incomplete_details": {"reason": "max_output_tokens"},
                        "output": [{"type": "function_call", "id": "fixture_item", "call_id": "fixture_call",
                                    "name": "lookup", "arguments": '{"city":', "status": "incomplete"}]}
        with self.wire(lambda: httpx.Response(200, json=partial_call)):
            with self.assertRaises(self.official.OpenAIError) as caught:
                await self.official.complete(request_for("responses"), self.credential, 4)
        self.assertEqual(caught.exception.status_code, 422)
        with self.stream_wire(sse({"type": "response.incomplete", "response": partial_call})):
            emitted = []
            with self.assertRaises(self.official.OpenAIError):
                async for e in self.official.stream(request_for("responses", True), self.credential, 4):
                    emitted.append(e["type"])
        self.assertNotIn("tool_calls", emitted)

    async def test_upstream_error_body_is_not_echoed(self):
        private_note = "internal-test-only-provider-detail"
        with self.wire(lambda: httpx.Response(401, json={"error": {"message": private_note}})) as seen:
            with self.assertRaises(self.official.OpenAIError) as caught:
                await self.official.complete(request_for("chat"), self.credential, 4.0)
        self.assertEqual(len(seen), 1)
        self.assertEqual(caught.exception.status_code, 401)
        self.assertNotIn(private_note, str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
