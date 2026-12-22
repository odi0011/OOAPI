import unittest
from unittest.mock import patch
import httpx
from app import gateway_api as api, chat, extra_chat


class Observations(unittest.TestCase):
    def test_trae_isolation(self):
        a,b = {},{}
        list(chat._trae_dispatch('token_usage','{"prompt_tokens":7}',a))
        list(chat._trae_dispatch('token_usage','{"prompt_tokens":9}',b))
        self.assertEqual(a['last_usage']['prompt_tokens'],7)

    def test_incomplete_and_cache(self):
        raw = 'data: {"type":"message_start","message":{"usage":{"input_tokens":5,"cache_read_input_tokens":4}}}\n'
        with self.assertRaises(extra_chat.ExtraChatError):
            list(extra_chat._stream_anthropic_sse(httpx.Response(200,text=raw),'test'))
        raw += 'data: {"type":"message_stop"}\n'
        usage = list(extra_chat._stream_anthropic_sse(httpx.Response(200,text=raw),'test'))[-1]
        self.assertEqual((usage['prompt_tokens'], usage['cache_read_tokens']),(9,4))

    def test_no_sale_on_failure(self):
        req = api.proto.CanonicalRequest('openai','m',[])
        with patch.object(api.pricing,'calculate_request_billing',return_value={'upstream_cost_od':0.4}):
            result = api._failed_usage(req,dict(group_id=2),1,req,{'completion_tokens':3},None)
        self.assertEqual((result['cost_od'], result['upstream_cost_od']),(0,0.4))

    def test_session_isolation(self):
        req = api.proto.CanonicalRequest('openai','m',[])
        def sid(key):
            return api._session_key({'session_id':'private'},dict(user_id=2,id=key,group_id=1),req)
        self.assertNotEqual(sid(1),sid(2))
        self.assertNotIn('private',str(sid(1)))

    def test_native_messages_tool(self):
        d=api.native_stream.Decoder("claude")
        events=[]
        for frame in [
            dict(type="content_block_start",index=3,content_block=dict(type="tool_use",id="a",name="lookup")),
            dict(type="content_block_delta",index=3,delta=dict(type="input_json_delta",partial_json='{"n":')),
            dict(type="content_block_delta",index=3,delta=dict(type="input_json_delta",partial_json='1}')),
            dict(type="content_block_stop",index=3),
            dict(type="message_stop")]:
            events.extend(d.events(frame))
        self.assertTrue(d.ended)
        self.assertEqual(events[0]["calls"][0]["function"]["arguments"],'{"n":1}')

    def test_native_responses(self):
        d=api.native_stream.Decoder("openai_responses")
        item=dict(type="function_call",call_id="t",name="lookup",arguments="{}")
        self.assertEqual(len(list(d.events(dict(type="response.output_item.done",item=item)))),1)
        self.assertFalse(d.ended)
        self.assertEqual(list(d.events(dict(type="response.completed",response=dict(output=[item],status="completed")))),[])
        self.assertTrue(d.ended)
        self.assertEqual(api.native_stream.safe_fields("openai_responses",dict(input="hello",api_key="dummy")),dict(input="hello"))

    def test_native_partial(self):
        d=api.native_stream.Decoder("openai_responses")
        with self.assertRaises(api.router.GatewayError):
            list(d.events(dict(type="response.incomplete")))

    def test_incomplete_and_unrequested_calls(self):
        req=api.proto.CanonicalRequest('openai','m',[])
        api._validate_result(req, [], 'length')
        api._validate_result(req, [], 'max_tokens')
        with self.assertRaises(api.router.GatewayError):
            api._validate_result(req,[],'content_filter')
        with self.assertRaises(api.router.GatewayError):
            api._validate_result(req,[dict(id='a',function=dict(name='unknown',arguments='{}'))],'tool_calls')
        req.tool_choice='required'
        with self.assertRaises(api.router.GatewayError):
            api._validate_result(req,[],'stop')
