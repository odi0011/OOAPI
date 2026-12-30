import unittest
from unittest.mock import patch
from app import gateway_router as router, gateway_db, platform_db, pricing, db, chat


class Routing(unittest.TestCase):
    def setUp(self):
        self.h=router.HealthTracker()
        self.enterContext(patch.object(router,'health_tracker',self.h))
        self.scope=('claude',True,'model',True)
        self.members=[dict(account_id=i,app=app,weight=weight,priority=1,enabled=True,
                           model_routes={'model':'original'})
                      for i,app,weight in [(1,'trae',3),(2,'newapi',1)]]
        self.enterContext(patch.object(db,'load_settings',return_value={'gateway':{'max_failover_attempts':1}}))
        self.enterContext(patch.object(gateway_db,'get_group',return_value=dict(enabled=True,strategy='lowest_latency',members=self.members)))
        self.enterContext(patch.object(pricing,'_account_cached_models_map',return_value={}))

    def first(self,scope=None,**kw):
        return router.select_candidates(1,model='model',scope=scope or self.scope,**kw)[0]['account_id']

    def test_route_preferences(self):
        from app import route_modes
        samples = {(1,"model","original"):dict(ms=150,hit=.15,success=.9,n=100),
                   (2,"model","original"):dict(ms=2000,hit=.97,success=1,n=100)}
        with (patch.object(route_modes,"samples",return_value=samples),
              patch.object(pricing,"resolve_model_price",return_value={}),
              ):
            for mode, aid in (("cache",2),("speed",1),("price",1),("stable",2),("balanced",2)):
                self.assertEqual(self.first(key_prefs={"model":mode}),aid)
            self.members[1]["_holds"]={"original":dict(reason="冷却",until=9999999999)}
            self.assertEqual(self.first(key_prefs={"model":"cache"}),1)

    def test_compatibility_before_attempt_limit(self):
        self.assertEqual(self.first(allowed_apps={'newapi'}),2)
        self.members[1]['model_routes']={'different':'native'}
        with self.assertRaises(router.GatewayError) as e:
            self.first(allowed_apps={'newapi'})
        self.assertEqual(e.exception.code,'unsupported_options')

    def test_scope(self):
        self.h.outcome(1,self.scope,ok=False,threshold=1)
        self.assertEqual(self.first(),2)
        self.assertEqual(self.first(('openai',True,'model',True)),1)
        self.assertEqual(self.first(('claude',False,'model',True)),1)
        self.h.outcome(2,self.scope,ok=False,threshold=1)
        with self.assertRaises(router.GatewayError) as e:
            self.first()
        self.assertEqual(e.exception.status_code,503)

    def test_ttft_and_weight(self):
        self.h.outcome(1,self.scope,ok=True,latency=17000,first=13000)
        self.h.outcome(2,self.scope,ok=True,latency=23000,first=2000)
        self.assertEqual(self.first(),2)
        self.assertEqual(sum(self.first(strategy='weighted_rr')==1 for _ in range(40)),30)

    def test_missing_ide_directory_never_forwards_public_alias(self):
        self.members[:] = self.members[:1]
        self.members[0].update(app="workbuddy_ai", model_routes={})
        with patch.object(chat, "cached_model_ids", return_value=None):
            with self.assertRaises(router.GatewayError) as error:
                self.first()
            self.assertEqual(error.exception.code, "catalog_unavailable")

    def test_mixed_limits_and_holds_status(self):
        self.members[:] = self.members[:1]
        self.members[0]["_holds"] = {"large": dict(until=9999999999, reason="模型冷却")}
        variants = [dict(_native="small", max_output_tokens=128000), dict(_native="large", max_output_tokens=500000)]
        trace = []
        with patch.object(pricing, "member_catalog", return_value={"model":{"_variants":variants}}):
            with self.assertRaises(router.GatewayError) as err:
                self.first(output_limit=384000, trace=trace)
            self.assertEqual(err.exception.code, "length_and_cooling")
            self.assertEqual(self.first(output_limit=384000, smart_adapt=True), 1)
        row = dict(status_code=503, account_id=None, error="正在冷却")
        for code in ("group_cooling", "length_and_cooling"):
            label, hint = gateway_db._status_summary(row, {"route":{"steps":trace+[dict(reason=code)]}})
            self.assertEqual(label, "参数不匹配")
            self.assertIn("128,000", hint)
            self.assertIn("冷却", hint)
        self.assertEqual(gateway_db._status_summary(row, {})[0], "模型冷却")
        self.assertEqual(gateway_db._status_summary(dict(row,status_code=429), {})[0], "请求限流")

    def test_unknown_does_not_displace_confirmed(self):
        self.members[0]['model_routes']={}
        with patch.object(chat,'cached_model_ids',return_value=None):
            self.assertEqual(self.first(key_prefs={'model':1}),2)


    def test_single_channel_denial_explains_reason(self):
        self.members[:] = self.members[:1]
        self.members[0]['app'] = 'workbuddy'
        self.assertEqual(self.first(), 1)
        self.h.deny_channel(1, self.scope)
        with self.assertRaisesRegex(router.GatewayError, '11128') as caught:
            self.first()
        self.assertEqual(caught.exception.code, 'policy_denied')
        self.assertEqual(self.first(('openai', True, 'model', False)), 1)
        self.h.route(1, self.scope).denied_until = 0
        self.assertEqual(self.first(), 1)

    def test_smart_does_not_rank_by_provider_category(self):
        self.members[0]['app'] = 'workbuddy'
        self.assertEqual(self.first(strategy='smart'),1)
        self.h.deny_channel(1,self.scope)
        self.assertEqual(self.first(strategy='smart'),2)

    def test_context_and_affinity(self):
        def meta(m):
            return {"model":{"_native":"original","context_length":m["account_id"]*100}}
        with patch.object(pricing,"member_catalog",side_effect=meta):
            self.assertEqual(self.first(input_estimate=150),2)
            with self.assertRaises(router.GatewayError):
                self.first(input_estimate=201)
            self.assertEqual(self.first(strategy="smart",affinity=2),2)
            self.h.deny_channel(2,self.scope)
            self.assertEqual(self.first(strategy="smart",affinity=2),1)

    def test_variant_length_trace_and_candidates(self):
        self.members[:] = self.members[:1]
        boundary = dict(_native='boundary', context_length=101, max_output_tokens=51)
        cases = [
            (dict(context_length=100, max_output_tokens=51), '输入超限', '100', '51'),
            (dict(context_length=101, max_output_tokens=50), '输出超限', '101', '50'),
            (dict(context_length=100, max_output_tokens=50), '输入和输出均超限', '100', '50'),
            (dict(context_length=100), '输入超限', '100', '未设置'),
            (dict(context_length='invalid', max_output_tokens=50), '输出超限', '未设置', '50'),
        ]
        for limits, cause, ctx, cap in cases:
            with self.subTest(limits=limits):
                variants = [dict(_native='small', **limits), boundary]
                catalog = {'model': {'_variants': variants}}
                args = dict(model='model', input_estimate=101, output_limit=51)
                with patch.object(pricing, 'member_catalog', return_value=catalog):
                    trace = []
                    candidates = router.select_candidates(1, **args, trace=trace)
                    self.assertEqual(candidates, router.select_candidates(1, **args))
                    self.assertEqual([m['upstream_model'] for m in candidates], ['boundary'])
                    self.assertEqual(trace[0], dict(account=1, reason=(
                        f'超出目录长度限制 · small · {cause} · 估算输入 101 / 上下文上限 {ctx} · '
                        f'请求输出 51 / 输出上限 {cap}')))
                    variants.pop()
                    with self.assertRaises(router.GatewayError) as caught:
                        router.select_candidates(1, **args)
                    self.assertEqual((caught.exception.status_code, caught.exception.code),
                                     (400, 'context_length_exceeded'))

    def test_variant_length_trace_sentinels(self):
        self.members[:] = self.members[:1]
        for limit in (None, 0, -1, True, 'invalid'):
            with self.subTest(limit=limit):
                catalog = {'model': dict(_native='v', context_length=limit, max_output_tokens=limit)}
                with patch.object(pricing, 'member_catalog', return_value=catalog):
                    self.assertEqual(self.first(input_estimate=101, output_limit=51), 1)
        catalog = {'model': dict(_native='v', context_length=100, max_output_tokens=50)}
        with patch.object(pricing, 'member_catalog', return_value=catalog):
            for inp, out, label in [(0, 51, '估算输入 未估算'), (101, 0, '请求输出 未指定')]:
                trace = []
                with self.subTest(inp=inp, out=out), self.assertRaises(router.GatewayError):
                    self.first(input_estimate=inp, output_limit=out, trace=trace)
                self.assertIn(label, trace[0]['reason'])

    def test_known_compatible_scope(self):
        scope=('openai_responses',True,'model',True,'low',True,False,None,None)
        self.h.outcome(2,scope,ok=True,latency=8000,first=6000)
        self.assertEqual(self.first(scope,strategy="smart"),2)
        self.assertEqual(self.first(scope[:4]+("high",)+scope[5:],strategy="smart"),1)

    def test_persistent_health_scoped_followup_isolation(self):
        import time
        self.h.persistent = True
        start = ("openai", True, "model", True, "", False, False)
        follow = start[:5] + (True,) + start[6:]
        existing = self.h.route(9, start)
        rows = [{"account_id": 1, "scope_key": self.h._scope_key(follow), "native_model": "original",
                 "denied_until": time.time() + 60}]
        with (patch.object(gateway_db, "load_health_states", side_effect=AssertionError("full scan")),
              patch.object(gateway_db, "candidate_health_states", return_value=rows) as query):
            self.assertEqual(self.first(start), 2)
            self.assertEqual(query.call_args.args[1], [self.h._scope_key(start), self.h._scope_key(follow)])
            self.assertIs(self.h.route(9, start), existing)
            query.return_value = []
            self.assertEqual(self.first(start), 1)
            self.assertEqual(query.call_count, 2)

    def test_stream_rechecks_budget_but_estimates_once_per_attempt(self):
        from app import gateway_api as api
        with (patch.object(api, "_estimate_prompt_tokens", side_effect=[567, 891]) as estimate,
              patch.object(api, "_reserve", return_value=512) as reserve):
            for aid in (1, 2):
                renew = api._stream_reserver(object(), {}, aid, "r", "m")
                renew()
                renew(768)
                renew(1024)
        self.assertEqual(estimate.call_count, 2)
        self.assertEqual([call.kwargs["prompt_estimate"] for call in reserve.call_args_list],
                         [567] * 3 + [891] * 3)

    def test_denied_followup_prevents_start(self):
        start=('openai',True,'model',True,'',False,False,None,None)
        result=start[:5]+(True,)+start[6:]
        self.h.deny_channel(1,result)
        self.assertEqual(self.first(start),2)
        self.assertEqual(self.first(start[:3]+(False,)+start[4:]),1)
        self.h.deny_channel(2,result)
        with self.assertRaises(router.GatewayError) as error:
            self.first(start)
        self.assertEqual(error.exception.code,'policy_denied')

    def test_in_account_variant_order_and_cooling_isolation(self):
        import time
        self.members[0].update(app='workbuddy', model_routes={})
        self.members[1].update(app='workbuddy', model_routes={})
        cache = {
            1: (time.time(), [
                {'id': 'deepseek-v4.1-flash', 'name': 'Flash', 'multiplier': 0.0, 'context_length': 100},
                {'id': 'deepseek-v4.1-flash-sg', 'name': 'Flash SG', 'multiplier': 0.11, 'context_length': 500},
            ]),
            2: (time.time(), [
                {'id': 'deepseek-v4.1-flash', 'name': 'Flash', 'multiplier': 0.0, 'context_length': 100},
                {'id': 'deepseek-v4.1-flash-sg', 'name': 'Flash SG', 'multiplier': 0.11, 'context_length': 500},
            ]),
        }
        scope = ('openai', True, 'deepseek-flash', False)
        with (patch.object(chat, '_models_cache', cache),
              patch.object(pricing, '_account_cached_models_map', side_effect=lambda aid: {m['id']: m for m in cache[aid][1]}),
              patch.object(db, 'load_settings', return_value={'gateway': {'max_failover_attempts': 2}})):
            cands = router.select_candidates(1, model='deepseek-flash', strategy='smart', scope=scope)
            self.assertEqual(
                [(m['account_id'], m['upstream_model'], m['_multiplier']) for m in cands],
                [
                    (1, 'deepseek-v4.1-flash', 0.0),
                    (1, 'deepseek-v4.1-flash-sg', 0.11),
                    (2, 'deepseek-v4.1-flash', 0.0),
                    (2, 'deepseek-v4.1-flash-sg', 0.11),
                ],
            )
            # Context limit skips small variant and keeps larger variant on same account
            large = router.select_candidates(1, model='deepseek-flash', strategy='smart', scope=scope, input_estimate=200)
            self.assertEqual([(m['account_id'], m['upstream_model']) for m in large],
                             [(1, 'deepseek-v4.1-flash-sg'), (2, 'deepseek-v4.1-flash-sg')])
            # Cooling flash on ALL accounts must NOT trigger 503 while -sg is healthy
            self.h.outcome(1, scope, ok=False, threshold=1, native='deepseek-v4.1-flash')
            self.h.outcome(2, scope, ok=False, threshold=1, native='deepseek-v4.1-flash')
            cands2 = router.select_candidates(1, model='deepseek-flash', strategy='smart', scope=scope)
            # smart rotates fairly within the same health tier, so only the
            # set of cooled-variant-free candidates is fixed.
            self.assertEqual(sorted((m['account_id'], m['upstream_model']) for m in cands2),
                             [(1, 'deepseek-v4.1-flash-sg'), (2, 'deepseek-v4.1-flash-sg')])
            # weighted_rr weights remain per-account regardless of variant count
            cache[2] = (time.time(), [{'id': 'deepseek-v4.1-flash-sg', 'name': 'Flash SG', 'multiplier': 0.11}])
            self.h._routes.clear()
            wins = sum(router.select_candidates(1, model='deepseek-flash', strategy='weighted_rr', scope=scope)[0]['account_id'] == 1
                       for _ in range(40))
            self.assertEqual(wins, 30)


    def test_smart_output_pool(self):
        self.members[:] = self.members[:1]
        variants = [dict(_native="short", max_output_tokens=128000),
                    dict(_native="long", max_output_tokens=500000)]
        self.enterContext(patch.object(pricing, "member_catalog", return_value={"model":{"_variants":variants}}))
        def select(limit=384000):
            return router.select_candidates(1, model="model", scope=self.scope, input_estimate=100,
                                            output_limit=limit, smart_adapt=True)
        self.assertEqual([m["upstream_model"] for m in select()], ["long"])
        self.h.outcome(1, self.scope, native="long", ok=False, threshold=1)
        self.assertEqual(select()[0]["_output_plan"]["effective"], 128000)
        self.assertEqual(select(8192)[0]["_output_plan"]["effective"], 8192)
        self.h.outcome(1, self.scope, native="short", ok=False, threshold=1)
        with self.assertRaises(router.GatewayError) as exc:
            select()
        self.assertEqual(exc.exception.status_code, 503)

    def test_shared_window_and_unknown(self):
        self.members[:] = self.members[:1]
        meta = dict(_native="one", max_output_tokens=128000, shared_context_tokens=1000)
        self.enterContext(patch.object(pricing, "member_catalog", return_value={"model":meta}))
        args = dict(model="model", smart_adapt=True, output_limit=384000)
        self.assertEqual(router.select_candidates(1, input_estimate=750, **args)[0]["_output_plan"]["effective"], 250)
        with self.assertRaises(router.GatewayError) as exc:
            router.select_candidates(1, input_estimate=1000, **args)
        self.assertIn("客户端", exc.exception.message)
        meta.clear()
        meta.update(_native="one", context_length=1000)
        self.assertEqual(router.select_candidates(1, input_estimate=750, **args)[0]["_output_plan"]["effective"], 384000)
        self.assertEqual(chat._relay_model_rows([dict(id="x", max_total_tokens=700)])[0]["shared_context_tokens"], 700)

    def test_native_limits(self):
        from app import gateway_protocols as proto, gateway_api, native_stream
        for protocol, field in (("claude","max_tokens"), ("openai_responses","max_output_tokens")):
            req = proto.parse_openai_chat(dict(model="m", messages=[dict(role="user", content="hi")], max_tokens=384000))
            req.protocol = protocol
            req.native_input = {field:384000}
            native = gateway_api._upstream_request(req, {"_output_plan":dict(requested=384000, effective=128000)})
            self.assertEqual(native_stream.payload(native)[field], 128000)
            self.assertEqual(req.native_input[field], 384000)
            self.assertEqual(req.max_tokens, 384000)


class InAccountVariantFailoverTest(unittest.TestCase):
    def test_in_account_variant_failover_end_to_end(self):
        import asyncio, secrets, tempfile, time
        from pathlib import Path
        from app import auth, gateway_api, gateway_protocols
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with (patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'panel.db'),
                  patch.object(router, 'health_tracker', router.HealthTracker())):
                db.init_db(); gateway_db.ensure_tables(); platform_db.ensure_tables()
                db.save_settings({'auth': {'registration_enabled': True, 'require_email_verification': False},
                                  'gateway': {'circuit_breaker_threshold': 1, 'max_failover_attempts': 1}})
                pw = secrets.token_urlsafe(12)
                auth.register_user('var-admin', pw)
                uid = auth.register_user('var-user', pw)['id']
                platform_db.adjust_user_balance(uid, 10)
                aid = db.create_account('workbuddy_ai', 'wb-multi', {}, {})
                gid = gateway_db.create_group({'name': 'multi', 'members': [{'account_id': aid}]})['id']
                key, raw = gateway_db.create_gateway_key(uid, {'group_id': gid, 'name': 'k'})
                cache = {aid: (time.time(), [
                    {'id': 'deepseek-v4.1-flash', 'name': 'Flash', 'multiplier': 0.0},
                    {'id': 'deepseek-v4.1-flash-sg', 'name': 'Flash SG', 'multiplier': 0.11},
                ])}
                calls = []
                async def mock_upstream(account_id, req):
                    calls.append((account_id, req.model))
                    if req.model == 'deepseek-v4.1-flash':
                        raise router.GatewayError('限流 429', status_code=429, code='upstream_throttled')
                    yield {'type': 'delta', 'text': 'hello from sg'}
                    yield {'type': 'usage', 'usage': {'prompt_tokens': 20, 'completion_tokens': 5}}
                with (patch.object(chat, '_models_cache', cache),
                      patch.object(gateway_api, '_stream_ide_bridge', mock_upstream)):
                    req1 = gateway_protocols.parse_openai_chat({
                        'model': 'deepseek-flash', 'messages': [{'role': 'user', 'content': 'hi'}],
                    })
                    info1 = router.validate_gateway_request(raw, client_ip='127.0.0.1', model='deepseek-flash')
                    res1 = asyncio.run(gateway_api._execute_nonstream(req1, info1, '127.0.0.1'))
                    self.assertEqual(res1.status_code, 200)
                    self.assertEqual(calls, [(aid, 'deepseek-v4.1-flash'), (aid, 'deepseek-v4.1-flash-sg')])

                    calls.clear()
                    req2 = gateway_protocols.parse_openai_chat({
                        'model': 'deepseek-flash', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True,
                    })
                    info2 = router.validate_gateway_request(raw, client_ip='127.0.0.1', model='deepseek-flash')
                    async def run_s():
                        res = await gateway_api._execute_stream(req2, info2, '127.0.0.1')
                        return ''.join([part async for part in res.body_iterator])
                    wire = asyncio.run(run_s())
                    self.assertIn('hello from sg', wire)
                    self.assertEqual(calls, [(aid, 'deepseek-v4.1-flash-sg')])

                    # Third call (stream): flash is now in circuit-breaker cooldown -> skips straight to -sg!
                    calls.clear()
                    info3 = router.validate_gateway_request(raw, client_ip='127.0.0.1', model='deepseek-flash')
                    wire3 = asyncio.run(run_s())
                    self.assertIn('hello from sg', wire3)
                    self.assertEqual(calls, [(aid, 'deepseek-v4.1-flash-sg')])

                rows = gateway_db.list_usage_logs(key_id=key['id'], is_superadmin=True)
                self.assertEqual(len(rows), 3)
                stats = gateway_db.account_usage_today(db.today_str())[aid]
                self.assertEqual(stats["calls"], 3)
                self.assertEqual(stats["input"], sum(r["prompt_tokens"] for r in rows))
                self.assertEqual(stats["output"], sum(r["completion_tokens"] for r in rows))
                totals = gateway_db.account_usage_totals()[aid]
                self.assertEqual(totals, {"calls": 3,
                    "tokens": sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)})
                for row in rows:
                    self.assertEqual(row['status_code'], 200)
                    self.assertEqual(row['native_model'], 'deepseek-v4.1-flash-sg')
                    self.assertEqual(row['native_multiplier'], 0.11)


                self.assertTrue(key['smart_adapt'])
                gateway_db.update_gateway_key(key['id'], {'smart_adapt': False}, user_id=uid)
                gateway_db.update_gateway_key(key['id'], {'name':'off'}, user_id=uid)
                self.assertFalse(gateway_db.lookup_gateway_key(raw)['smart_adapt'])
                gateway_db.update_gateway_key(key['id'], {'smart_adapt': True}, user_id=uid)
                gateway_db.update_gateway_key(key['id'], {'name': 'updated'}, user_id=uid)
                self.assertTrue(gateway_db.lookup_gateway_key(raw)['smart_adapt'])
                with self.assertRaises(ValueError):
                    gateway_db.update_gateway_key(key['id'], {'smart_adapt':'false'}, user_id=uid)
                for model, cap in zip(cache[aid][1], (128, 256)):
                    model['max_output_tokens'] = cap
                for stream in (True, False):
                    with db.db() as conn:
                        conn.execute("DELETE FROM model_variant_backoff WHERE account_id=?", (aid,))
                    calls.clear()
                    budgets = []
                    original = gateway_api._reserve
                    def reserve(request, *args, **kwargs):
                        value = original(request, *args, **kwargs)
                        budgets.append(value)
                        return value
                    async def capture(account_id, request):
                        calls.append(request.max_tokens)
                        if request.max_tokens == 128:
                            raise router.GatewayError('limited', status_code=429)
                        yield {'type':'delta', 'text':'ok'}
                    with (patch.object(chat, '_models_cache', cache),
                          patch.object(chat, 'wb_catalog_fresh', return_value=True),
                          patch.object(router, 'health_tracker', router.HealthTracker()),
                          patch.object(gateway_api, '_reserve', reserve),
                          patch.object(gateway_api, '_stream_ide_bridge', capture)):
                        request = gateway_protocols.parse_openai_chat(dict(model='deepseek-flash', stream=stream,
                            max_tokens=384000, messages=[dict(role='user', content='hi')]))
                        info = router.validate_gateway_request(raw, client_ip='127.0.0.1', model=request.model)
                        async def execute():
                            if stream:
                                result = await gateway_api._execute_stream(request, info, '127.0.0.1')
                                return ''.join([part async for part in result.body_iterator])
                            return (await gateway_api._execute_nonstream(request, info, '127.0.0.1')).body.decode()
                        self.assertIn('ok', asyncio.run(execute()))
                        self.assertEqual(calls, [128, 256])
                        self.assertEqual(budgets, calls)
                        self.assertEqual(request.max_tokens, 384000)
                        self.assertEqual([s['output_plan']['effective'] for s in info['_route']['steps']
                                          if 'output_plan' in s], calls)
