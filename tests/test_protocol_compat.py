import json
import unittest
from app import gateway_protocols as p


def parse(chunks):
    return [json.loads(line[6:]) for line in ''.join(chunks).splitlines()
            if line.startswith('data: ') and line != 'data: [DONE]']


class ProtocolTest(unittest.TestCase):
    call = {'id':'call_i', 'function':{'name':'weather','arguments':'{"city":"NY"}'}}

    def test_responses(self):
        args = ('openai_responses','chatcmpl_1','model')
        for text in ('hi', ''):
            chunks = p.stream_start_chunks(*args)
            chunks.extend(p.stream_delta_chunk(*args,c) for c in text)
            chunks.extend(p.stream_end_chunks(*args,text,{},0,tool_calls=[self.call]))
            events = parse(chunks)
            self.assertEqual([e['sequence_number'] for e in events],list(range(len(events))))
            self.assertEqual(events[-1]['type'],'response.completed')
            output = events[-1]['response']['output']
            self.assertEqual([e['item'] for e in events if e['type']=='response.output_item.done'],output)
            for e in events:
                if 'item_id' in e:
                    self.assertEqual(e['item_id'],output[e['output_index']]['id'])
            self.assertEqual(events[-3]['type'],'response.function_call_arguments.done')
            self.assertEqual(events[-3]['arguments'],self.call['function']['arguments'])

    def test_failure(self):
        p.stream_start_chunks('openai_responses','x','m')
        e, = parse([p.response_failure('x','m','failed')])
        self.assertEqual((e['sequence_number'],e['response']['status']),(2,'failed'))

    def test_chat_and_claude(self):
        start, = parse(p.stream_start_chunks('openai','x','m'))
        self.assertEqual(start['choices'][0]['delta']['role'],'assistant')
        chunks = p.stream_start_chunks('claude','x','m')
        chunks.extend(p.stream_end_chunks('claude','x','m','',{},0,tool_calls=[self.call]))
        events = parse(chunks)
        self.assertEqual(events[-2]['delta']['stop_reason'],'tool_use')
        self.assertEqual(events[-4]['delta']['partial_json'],self.call['function']['arguments'])

    def test_reasoning_not_user(self):
        req = p.parse_openai_responses(dict(model='m',input=[dict(type='reasoning'), 'hello']))
        self.assertEqual(req.messages,[dict(role='user',content='hello')])

    def test_responses_tool_projection_and_adaptive_thinking(self):
        from app import model_registry
        req = p.parse_openai_responses(dict(model='deepseek-flash',input='test',tools=[
            dict(type='web_search'),
            dict(type='function',name='read_fixture',parameters={'type':'object'})
        ]))
        self.assertEqual([x['function']['name'] for x in req.to_openai_body()['tools']],['read_fixture'])
        self.assertEqual(model_registry.reasoning_options('deepseek-flash',{'thinking':{'type':'adaptive'}}),
                         {'thinking':{'type':'enabled'}})

    def test_gemini_tool_roundtrip(self):
        body=p.format_gemini_response('m','',{},tool_calls=[self.call])
        model=body['candidates'][0]['content']
        call,=model['parts']
        returned={'role':'user','parts':[{'functionResponse':{'name':call['functionCall']['name'],'response':{'ok':True}}}]}
        request=p.parse_gemini_generate('m',{'contents':[model,returned]})
        p.validate_tools(request.messages)
        self.assertEqual(request.messages[-1]['tool_call_id'],self.call['id'])
