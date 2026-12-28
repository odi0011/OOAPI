import json
from unittest.mock import patch
from fastapi.testclient import TestClient
from test_gateway_regressions import Base
from app import main, gateway_api, gateway_db, response_history

class Continuation(Base):
    def setUp(self):
        super().setUp()
        self.aid = self.make_account()
        _, self.key, raw, self.info = self.make_group_key(self.aid, smart_adapt=True)
        self.client = TestClient(main.app, headers={"Authorization":"Bearer "+raw})
        self.seen = []
        async def source(aid, req):
            self.seen.append(req.messages)
            yield {"type":"delta","text":"answer"}
            yield {"type":"finish","reason":"stop"}
            yield {"type":"usage","usage":{"prompt_tokens":10,"completion_tokens":2}}
        self.enterContext(patch.object(gateway_api,"_stream_ide_bridge",source))

    def send(self, **data):
        return self.client.post('/v1/responses',json={"model":"deepseek-flash",**data})

    def test_continuation(self):
        for stream in (False,True):
            first = self.send(input="first", stream=stream)
            self.assertEqual(first.status_code,200,first.text[:250])
            if stream:
                payloads=[json.loads(x[6:]) for x in first.text.splitlines() if x.startswith("data: {")]
                rid=next(x['response']['id'] for x in payloads if x.get('type')=='response.completed')
            else:
                rid=first.json()['id']
            r=self.send(input="second",previous_response_id=rid)
            self.assertEqual(r.status_code,200,r.text[:200])
            self.assertEqual([x["content"] for x in self.seen[-1]],["first","answer","second"])
            with self.assertRaisesRegex(Exception,'previous_response_id'):
                response_history.prepare(dict(self.info,id=9999),dict(model="deepseek-flash",input="x",previous_response_id=rid))
        no_store=self.send(input="private",store=False)
        self.assertEqual(self.send(input="x",previous_response_id=no_store.json()["id"]).status_code,400)
        row=gateway_db.list_usage_logs()[0]
        self.assertIn("previous_response_id",row["error"])
        self.assertEqual(row["cost_od"],0)

    def test_tools(self):
        call=dict(type="function_call",name="run",arguments="{}",call_id="c")
        result=dict(type="function_call_output",call_id="c",output="ok")
        r=self.send(input=["hello",call,call,result,result])
        self.assertEqual(r.status_code,200,r.text[:180])
        self.assertEqual(len(self.seen[-1]),3)
        for items in ([call,result,dict(result,output="other")],[result],[call]):
            r=self.send(input=items)
            self.assertEqual(r.status_code,400,r.text[:180])
        self.assertEqual(len(self.seen),1)
        second = dict(call,call_id="b")
        r = self.send(input=["hi", call, second, dict(result,call_id="b"),result])
        self.assertEqual(r.status_code,200,r.text[:160])
        self.assertEqual([m["tool_call_id"] for m in self.seen[-1] if m["role"]=="tool"],["c","b"])
