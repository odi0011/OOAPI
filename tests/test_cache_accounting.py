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
