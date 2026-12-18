from unittest import TestCase
from decimal import Decimal
import sqlite3, json
from app import reconciliation as rec


class ReceiptTests(TestCase):
    def setUp(self):
        self.row=dict(log_id=1,request_id='upstream-1',native_app='sub2api',native_model='model',
                      completion_tokens=6,cost_od=.03,upstream_cost_od=.05,attempt=0,
                      price_snapshot=json.dumps({'meter':{'basis':'tokens'}}))
        self.item=dict(request_id='upstream-1',model='model',output_tokens=6,actual_cost=.02)

    def test_ambiguous_or_mismatched(self):
        self.assertIsNone(rec.amount(self.row,[self.item,self.item]))
        for change in [dict(model='other'),dict(request_id='other'),dict(output_tokens=5),
                       dict(actual_cost=None),dict(actual_cost=-1),dict(actual_cost=float('nan'))]:
            self.assertIsNone(rec.amount(self.row,[dict(self.item,**change)]))

    def test_newapi_units(self):
        row=dict(self.row,native_app='newapi')
        item=dict(request_id='upstream-1',model_name='model',completion_tokens=6,type=2,quota=500)
        self.assertIsNone(rec.amount(row,[item]))
        self.assertEqual(rec.amount(row,[item],500000)[0],Decimal('.001'))
        self.assertEqual(rec.amount(self.row,[dict(self.item,actual_cost=0)])[0],0)

    def test_settle_once(self):
        c=sqlite3.connect(':memory:')
        c.executescript("""create table usage_receipts(log_id,attempt,due);
            insert into usage_receipts values(1,0,1);
            create table gateway_usage_logs(id,cost_od,upstream_cost_od,profit_od,price_snapshot);
            insert into gateway_usage_logs values(1,.03,.05,-.02,'{}');""")
        for price in [.02,.01]:
            rec.settle(c,self.row,rec.amount(self.row,[dict(self.item,actual_cost=price)]),None,1)
        self.assertEqual(c.execute('select cost_od,upstream_cost_od,profit_od from gateway_usage_logs').fetchone(),(.03,.02,.01))
        c.close()

    def test_workbuddy_band(self):
        from app import pricing
        from unittest.mock import patch
        from contextlib import nullcontext
        c=sqlite3.connect(':memory:')
        c.execute('create table gateway_usage_logs(id,account_id,native_model,status_code,native_app,created_at,prompt_tokens,cache_read_tokens,completion_tokens,price_snapshot)')
        for band,credits in [('peak',2),('off_peak',1)]:
            snapshot=json.dumps(dict(cost={},market=dict(rate_band=band),meter=dict(
                basis='credits',unit_credit_cost_od='.01',token_estimate_od='.01',credits=credits)))
            for i in range(9):
                c.execute("insert into gateway_usage_logs values(?,1,'x',200,'workbuddy',datetime('now'),100,90,1,?)",(i,snapshot))
        with patch.object(rec.db,'db',return_value=nullcontext(c)):
            for band,value in [('peak',2),('off_peak',1)]:
                self.assertEqual(pricing._credit_adjustment(1,'x',{},.01,100,90,1,band),(value,9))
            self.assertIsNone(pricing._credit_adjustment(2,'x',{},.01,100,90,1,'peak'))
        c.close()

    def test_dated_entitled_model(self):
        from app import pricing
        from unittest.mock import patch
        short='deepseek/deepseek-v4.1-flash'
        actual=short+'-1214-free'
        member=dict(app='newapi',account_id=1,model_routes={'deepseek-flash':short})
        with patch.object(pricing,'_account_cached_models_map',return_value={actual:dict(id=actual,_tokenrouter=True)}):
            self.assertEqual(pricing.member_catalog(member)['deepseek-flash']['_native'],actual)
        self.assertEqual(member['model_routes']['deepseek-flash'],short)

    def test_sub2api_isolation(self):
        row=dict(self.row,prompt_tokens=5887,cache_read_tokens=2409,cache_write_tokens=0,completion_tokens=5)
        after=dict(requests=1,actual_cost=.0289876,input_tokens=3478,cache_read_tokens=2409,cache_creation_tokens=0,output_tokens=5)
        before=dict.fromkeys(after,0)
        self.assertEqual(rec.counter_delta(row,before,after)[0],Decimal('.0289876'))
        for key in ['requests','input_tokens','output_tokens','cache_read_tokens','cache_creation_tokens']:
            self.assertIsNone(rec.counter_delta(row,before,{**after,key:after[key]+1}))
