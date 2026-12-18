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
        self.enterContext(patch.object(platform_db,'list_group_unified_prices',return_value={}))
        self.enterContext(patch.object(pricing,'_account_cached_models_map',return_value={}))

    def first(self,scope=None,**kw):
        return router.select_candidates(1,model='model',scope=scope or self.scope,**kw)[0]['account_id']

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
        with patch.object(platform_db,'list_account_billings',return_value={}), patch.object(
            pricing,'compute_account_model_pricing',return_value={'composite_sale':1}):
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

    def test_known_compatible_scope(self):
        scope=('openai_responses',True,'model',True,'low',True,False,None,None)
        self.h.outcome(2,scope,ok=True,latency=8000,first=6000)
        self.assertEqual(self.first(scope,strategy="smart"),2)
        self.assertEqual(self.first(scope[:4]+("high",)+scope[5:],strategy="smart"),1)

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
