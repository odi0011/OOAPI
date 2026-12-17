import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from datetime import datetime
from app import db,gateway_db,pricing,official_rates as rates

class RateTest(unittest.TestCase):
    def setUp(self):
        d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db,DATA_DIR=d,DB_PATH=d/'test.db'))
        db.init_db()
        gateway_db.ensure_tables()

    def test_rates(self):
        for day,hour,expected in [(17,8,False),(17,9,True),(17,12,False),(17,14,True),(17,18,False),(19,10,False)]:
            ts=datetime(2026,12,day,hour,tzinfo=rates.CN).timestamp()
            self.assertEqual(rates.peak(ts),expected)
            q=pricing.resolve_model_price('deepseek/deepseek-v4.1-flash-1214-free',ts)
            self.assertEqual(q['input_per_m'],0.30 if expected else 0.15)
            self.assertEqual(float(pricing._calc_tokens_od(q,prompt_tokens=1000000,cache_read_tokens=1000000)),0.006 if expected else 0.003)
        self.assertFalse(rates.peak(datetime(2027,2,8,10,tzinfo=rates.CN).timestamp()))
        self.assertEqual(pricing.resolve_model_price('deepseek-r1')['source'],'fallback')

    def test_sync(self):
        rows=[dict(model_id='hy4flash-free',input_per_m=0,provider='other'),
              dict(model_id='deepseek-flash',input_per_m=99,provider='other')]
        gateway_db.upsert_model_price_override('deepseek-v4-pro',dict(input_per_m=7,output_per_m=8))
        with patch.object(pricing,'_fetch_litellm',return_value=rows):
            pricing.sync_official_prices('litellm')
        self.assertEqual(pricing.resolve_model_price('deepseek-v4-pro')['input_per_m'],7)
        self.assertEqual(pricing.resolve_model_price('deepseek-flash')['source'],'deepseek')
        self.assertIsNone(gateway_db.get_model_price_row('hy4flash'))

    def test_snapshot(self):
        gateway_db.record_usage(key_id=None,user_id=None,group_id=None,account_id=None,
            protocol='openai',model='deepseek-flash',prompt_tokens=4,completion_tokens=2,
            price_snapshot={'test':1})
        self.assertNotIn('price_snapshot',gateway_db.list_usage_logs(is_superadmin=False)[0])
        self.assertEqual(gateway_db.list_usage_logs(is_superadmin=True)[0]['price_snapshot'],{'test':1})
