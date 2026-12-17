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

