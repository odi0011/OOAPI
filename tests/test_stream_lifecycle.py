import unittest
from unittest.mock import patch
import httpx
from app import gateway_api as api


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.req = api.proto.CanonicalRequest('openai','model',[],True)
        self.secret = dict(id=1, app='newapi')
        self.responses = []
        self.count = 0

        def send(request):
            self.count += 1
            return self.responses.pop(0)

        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        self.addAsyncCleanup(client.aclose)
        self.enterContext(patch.object(api.router,'get_async_client',return_value=client))
        self.enterContext(patch.object(api,'_account_proxy',return_value=None))
        self.enterContext(patch.object(api.chat,'relay_route_candidates',return_value=[
            dict(base_url='https://example.invalid',key='demo')]*2))

    async def stream(self):
        return [x async for x in api._stream_relay(self.secret,self.req,{},2)]

    async def test_policy(self):
        self.responses = [httpx.Response(400,json=dict(code=11128,retry_policy={'retry':False})) for _ in range(2)]
        with self.assertRaises(api.router.GatewayError) as err:
            await self.stream()
        self.assertEqual(err.exception.status_code,400)
        with self.assertRaises(api.router.GatewayError):
            await api._call_relay_nonstream(self.secret,self.req,{},2)
        self.assertEqual(self.count,2)

    async def test_early_eof_and_inband_error(self):
        for tail in ['','data: {"error":{"message":"error"}}\n','data: invalid\n']:
            self.responses = [httpx.Response(200,text='data: {"choices":[{"delta":{"content":"a"}}]}\n'+tail)]
            with self.assertRaises(api.router.GatewayError):
                await self.stream()
        self.assertEqual(self.count,3)

    async def test_success(self):
        self.responses=[httpx.Response(200,text='data: {"choices":[{"delta":{"content":"ok"}}]}\ndata: [DONE]\n')]
        self.assertEqual(await self.stream(),[dict(type='delta',text='ok')])

    async def test_explicit_timeout_cancels_pending_read(self):
        import asyncio
        stopped=asyncio.Event()
        async def wait():
            try:
                await asyncio.sleep(20)
                yield {}
            finally:
                stopped.set()
        with self.assertRaises(api.router.GatewayError) as e:
            await anext(api._with_keepalive(wait(),0.02))
        self.assertEqual(e.exception.status_code,504)
        self.assertTrue(stopped.is_set())

    async def test_truncated_response(self):
        for protocol,expected in [('openai','length'),('claude','max_tokens'),
                                  ('openai_responses','response.incomplete'),('gemini','MAX_TOKENS')]:
            api.proto.stream_start_chunks(protocol,'abc','model')
            out=api.proto.stream_end_chunks(protocol,'abc','model','partial',{},0,finish_reason='length')
            self.assertIn(expected,''.join(out))

    async def test_rejection(self):
        for payload in [{'code':11128},{'retry_policy':{'retry':False}}]:
            with self.assertRaises(api.chat.ChatError) as e:
                api.chat._check_upstream_policy(payload)
            self.assertEqual(e.exception.result,'UPSTREAM_REJECTED')

    async def test_endpoint_failover(self):
        from unittest.mock import AsyncMock
        candidates=[{'account_id':1},{'account_id':2}]
        self.enterContext(patch.object(api,'_candidates',AsyncMock(return_value=candidates)))
        self.enterContext(patch.object(api.db,'load_settings',return_value={}))
        self.enterContext(patch.object(api.db,'get_account_secret',return_value={'app':'workbuddy'}))
        self.enterContext(patch.object(api.router,'health_tracker',api.router.HealthTracker()))
        self.enterContext(patch.object(api,'_reserve',return_value=512))
        self.enterContext(patch.object(api.gateway_db,'release_charge'))
        log=self.enterContext(patch.object(api.gateway_db,'record_usage'))
        self.enterContext(patch.object(api.pricing,'calculate_request_billing',return_value=dict(
            sale_cost_od=0,upstream_cost_od=0,profit_od=0,pricing_source='optimal',billing_mode='standard')))
        for mode in ('rejected','early','late','exhausted'):
            ids=[]
            async def source(aid,req):
                ids.append(aid)
                if mode=='exhausted':
                    raise api.router.GatewayError('failed',status_code=502)
                if aid==1:
                    if mode=='late':
                        yield dict(type='delta',text='partial')
                    if mode=='rejected':
                        raise api.router.GatewayError('11128',status_code=400,code='policy_denied')
                    raise api.router.GatewayError('lost',status_code=502)
                yield dict(type='delta',text='final')
            req=api.proto.CanonicalRequest('claude','model',[],True)
            with patch.object(api,'_stream_ide_bridge',source):
                res=await api._execute_stream(req,dict(id=1,user_id=1,group_id=1),'')
                wire=res.body.decode() if mode in ('rejected','exhausted') else ''.join([part async for part in res.body_iterator])
            self.assertEqual(ids,[1,2] if mode in ('early','exhausted') else [1])
            self.assertEqual(log.call_args.kwargs['status_code'],dict(early=200,rejected=400,late=502,exhausted=502)[mode])
            self.assertIn({'early':'message_stop','late':'event: error','rejected':'policy_denied','exhausted':'bad_gateway'}[mode],wire)
            if mode=='exhausted':
                self.assertNotIn('failed',wire)
            if mode=='late':
                self.assertNotIn('message_stop',wire)
