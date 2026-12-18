import json
import unittest
from decimal import Decimal
from app import gateway_protocols as proto, pricing, usage


class CacheAccounting(unittest.TestCase):
    def test_deepseek_tokenrouter(self):
        raw = dict(prompt_tokens=31300,prompt_cache_hit_tokens=26880,prompt_cache_miss_tokens=4420,
                   completion_tokens=251, prompt_tokens_details={"cached_tokens":26880})
        actual = usage.extract(raw)
        self.assertEqual(actual["cache_read_tokens"],26880)
        self.assertEqual(actual["prompt_tokens"],31300)
        price = dict(input_per_m=.36,output_per_m=1.44,cache_read_per_m=.0072)
        self.assertEqual(pricing._calc_tokens_od(price,**actual),Decimal("0.00214618"))
        del raw["prompt_tokens"]
        self.assertEqual(usage.extract(raw),actual)

    def test_partial_frames_and_aliases(self):
        raw = usage.merge({},dict(prompt_tokens=100,prompt_cache_hit_tokens=60))
        usage.merge(raw,dict(completion_tokens=5))
        self.assertEqual(usage.extract(raw)["cache_read_tokens"],60)
        self.assertEqual(usage.extract(dict(prompt_tokens=10,prompt_cache_hit_tokens=15))["cache_read_tokens"],10)
        self.assertEqual(usage.extract(dict(input_tokens=100,input_tokens_details=dict(cached_tokens=60))),usage.extract({**raw,'completion_tokens':0}))

    def test_downstream_roundtrips(self):
        expected=usage.extract(dict(input_tokens=20,cache_read_input_tokens=60,cache_creation_input_tokens=20,output_tokens=5))
        self.assertEqual(expected["prompt_tokens"],100)
        self.assertEqual(usage.extract(proto.format_claude_message("t","m","ok",expected)["usage"]),expected)
        for fn in (proto.format_openai_chat,proto.format_openai_responses):
            self.assertEqual(usage.extract(fn("t","m","ok",expected)["usage"])["cache_read_tokens"],60)
        wire=proto.stream_end_chunks("openai","t","m","ok",expected,0)
        self.assertEqual(json.loads(wire[0][6:])["usage"]["prompt_tokens_details"]["cached_tokens"],60)

    def test_cache_write_pricing_not_double_charged(self):
        rates = dict(input_per_m=1, output_per_m=4, cache_read_per_m=.1, cache_write_per_m=1.25)
        actual = usage.extract(dict(input_tokens=20, output_tokens=5,
                                    cache_read_input_tokens=60, cache_creation_input_tokens=20))
        # 20 normal input + 60 cache read + 20 cache write + 5 output, not input again for writes.
        self.assertEqual(pricing._calc_tokens_od(rates, **actual), Decimal("0.00007100"))
        # Without a configured write price, writes stay billed as ordinary input.
        no_write = dict(rates, cache_write_per_m=0)
        self.assertEqual(pricing._calc_tokens_od(no_write, **actual), Decimal("0.00006600"))

    def test_extract_aliases_and_zero_frame_merge(self):
        self.assertEqual(usage.extract(dict(prompt_tokens=0, prompt_cache_hit_tokens=100))["prompt_tokens"], 100)
        self.assertEqual(usage.extract(dict(prompt_tokens=100, prompt_tokens_details=dict(
            cached_tokens=60, cache_creation_tokens=5)))["cache_write_tokens"], 5)
        merged = usage.merge({}, dict(prompt_tokens=100, input_tokens=50, prompt_tokens_details=dict(cached_tokens=60)))
        usage.merge(merged, dict(prompt_tokens=0, input_tokens=0,
                                 prompt_tokens_details=dict(cached_tokens=0), completion_tokens=7))
        self.assertEqual(merged["prompt_tokens"], 100)
        self.assertEqual(merged["input_tokens"], 50)
        self.assertEqual(merged["prompt_tokens_details"]["cached_tokens"], 60)
        self.assertEqual(merged["completion_tokens"], 7)

    def test_anthropic_stream_keeps_message_delta_cache_fields(self):
        import httpx
        from app import extra_chat
        raw = (
            'data: {"type":"message_start","message":{"usage":{"input_tokens":5,"output_tokens":1,'
            '"cache_read_input_tokens":4,"cache_creation_input_tokens":3}}}\n'
            'data: {"type":"message_delta","usage":{"input_tokens":0,"output_tokens":8,'
            '"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}\n'
            'data: {"type":"message_stop"}\n'
        )
        result = list(extra_chat._stream_anthropic_sse(httpx.Response(200, text=raw), "test"))[-1]
        self.assertEqual((result["prompt_tokens"], result["completion_tokens"]), (12, 8))
        self.assertEqual((result["cache_read_tokens"], result["cache_write_tokens"]), (4, 3))

    def test_native_claude_usage_survives_zero_delta(self):
        from app import native_stream
        decoder = native_stream.Decoder("claude")
        list(decoder.events(dict(type="message_start", message=dict(usage=dict(
            input_tokens=50, output_tokens=1, cache_read_input_tokens=30, cache_creation_input_tokens=10)))))
        list(decoder.events(dict(type="message_delta", delta=dict(stop_reason="end_turn"), usage=dict(
            input_tokens=0, output_tokens=9, cache_read_input_tokens=0, cache_creation_input_tokens=0))))
        list(decoder.events(dict(type="message_stop")))
        self.assertTrue(decoder.ended)
        actual = usage.extract(decoder.usage)
        self.assertEqual((actual["prompt_tokens"], actual["completion_tokens"]), (90, 9))
        self.assertEqual((actual["cache_read_tokens"], actual["cache_write_tokens"]), (30, 10))

    def test_trae_token_usage_keeps_cache_fields(self):
        from app import chat
        state = {}
        list(chat._trae_dispatch("token_usage", json.dumps({
            "prompt_tokens": 100, "completion_tokens": 10, "cache_read_input_tokens": 60,
            "cache_creation_input_tokens": 5,
        }), state))
        last = state["last_usage"]
        self.assertEqual((last["prompt_tokens"], last["completion_tokens"]), (100, 10))
        self.assertEqual((last["cache_read_tokens"], last["cache_write_tokens"]), (60, 5))
