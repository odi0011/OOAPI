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
