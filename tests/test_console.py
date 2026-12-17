"""Regression tests using a fresh SQLite database, with no scheduler or external requests."""

import asyncio
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, gateway_api, gateway_db, gateway_protocols, main, platform_db, pricing, providers


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / 'panel.db'))
        self.enterContext(patch.object(main, '_balance_cache', {}))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({'auth': {'registration_enabled': True, 'require_email_verification': False}})
        self.password = secrets.token_urlsafe(18)
        self.admin = auth.register_user('console-admin', self.password)
        self.uid = auth.register_user('console-user', self.password)['id']
        self.aid = db.create_account('zcode', 'demo', {}, {})
        self.gid = gateway_db.create_group({'name': 'test', 'members': [{'account_id': self.aid}]})['id']

    def key(self, **limits):
        return gateway_db.create_gateway_key(self.uid, {'group_id': self.gid, 'name': 'demo', **limits})[0]

    def charge(self, key, price):
        return gateway_db.record_usage(key_id=key['id'], user_id=self.uid, group_id=self.gid,
                                       account_id=self.aid, protocol='openai', model='example',
                                       prompt_tokens=3, completion_tokens=5, cost_od=price)

    def test_zcode_balance(self):
        with patch.object(providers, '_zcode_get', return_value={'plans': [{}], 'availableBalance': 0}):
            self.assertEqual(main.api_balance(self.aid)['values'], {'credits_total': 0, 'plan_count': 1})
        with patch.object(providers, '_zcode_get', side_effect=providers.ProviderError('expired', result='AUTH_EXPIRED')):
            self.assertIn('重新授权', main.api_balance(self.aid, refresh=True)['warning'])
        with patch.object(providers, '_zcode_get', return_value={'plans': []}):
            self.assertNotIn('credits_total', main.api_balance(self.aid, refresh=True)['values'])

    def test_key_contract(self):
        key = self.key(quota_limit_od=0, rpm_limit=0)
        self.assertIsNone(key['quota_limit_od'])
        self.assertIsNone(key['rpm_limit'])
        self.assertEqual(self.key(quota_od=10, rpm_limit=5)['quota_limit_od'], 10)
        changed = gateway_db.update_gateway_key(key['id'], {'quota_limit_od': 10, 'rpm_limit': 5}, user_id=self.uid)
        self.assertEqual((changed['quota_limit_od'], changed['rpm_limit']), (10, 5))
        for value in (1.5, -1, 100001, True):
            with self.assertRaises(ValueError):
                self.key(rpm_limit=value)

    def test_preview_and_groups(self):
        gateway_db.upsert_model_price_override('example', {'input_per_m': 2, 'output_per_m': 5})
        preview = pricing.compute_optimal_unified_price(self.gid, 'example')
        self.assertEqual(preview['max_cost']['output_per_m'], 5)
        self.assertEqual(preview['weighted_cost']['input_per_m'], 2)
        self.assertEqual(len(preview['weighted_cost']), 4)
        group, = gateway_db.list_groups(user_id=self.uid, is_superadmin=False)
        self.assertEqual(set(group), {'id', 'name', 'description', 'member_count'})
        self.assertEqual(group['member_count'], 1)

    def test_lifetime_totals(self):
        codes = platform_db.create_redeem_codes({'count': 25, 'amount_od': 1}, created_by=self.admin['id'])
        for item in codes:
            platform_db.redeem_code_for_user(item['code'], user_id=self.uid)
        key = self.key()
        self.charge(key, 0.00000012)
        gateway_db.delete_gateway_key(key['id'], user_id=self.uid)
        self.assertEqual(platform_db.user_totals(self.uid), {'balance_od': 24.99999988, 'total_spent_od': 0.00000012,
                                                             'total_redeemed_od': 25, 'key_count': 0})

    def test_redeem_concurrently(self):
        item, = platform_db.create_redeem_codes({'max_uses': 10, 'amount_od': 3}, created_by=self.admin['id'])

        def redeem(_):
            try:
                platform_db.redeem_code_for_user(item['code'], user_id=self.uid)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sum(pool.map(redeem, range(6))), 1)
        self.assertEqual(platform_db.get_user_balance(self.uid), 3)
        self.assertEqual(platform_db.list_redeem_codes()[0]['used_count'], 1)

    def test_concurrent_settlement(self):
        platform_db.adjust_user_balance(self.uid, 2)
        key = self.key(quota_limit_od=1)

        def charge(_):
            try:
                self.charge(key, 0.6)
                return 200
            except gateway_db.SettlementError as error:
                return error.status_code

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sorted(pool.map(charge, range(4))), [200, 429, 429, 429])
        self.assertEqual(platform_db.get_user_balance(self.uid), 1.4)
        self.assertEqual(gateway_db.list_gateway_keys(user_id=self.uid)[0]['used_od'], 0.6)
        with self.assertRaises(gateway_db.SettlementError) as rejected:
            self.charge(self.key(), 1.5)
        self.assertEqual(rejected.exception.status_code, 402)
        gateway_db.update_group(self.gid, {'daily_limit_od': 0.8})
        with self.assertRaises(gateway_db.SettlementError):
            self.charge(self.key(), 0.3)
        self.assertEqual(platform_db.user_totals(self.uid)['total_spent_od'], 0.6)

    def test_stream_budget_and_release(self):
        platform_db.adjust_user_balance(self.uid, 1)
        key = {**self.key(quota_limit_od=0.002), 'group_strategy': 'smart'}
        request = gateway_protocols.parse_plain_chat({'prompt': 'test', 'model': 'example', 'stream': True})
        calls = []

        async def upstream(aid, req):
            calls.append(aid)
            yield {'type': 'delta', 'text': 'ok'}
            yield {'type': 'usage', 'usage': {'prompt_tokens': 4, 'completion_tokens': 2}}

        async def check():
            first = (await gateway_api._execute_stream(request, key, '')).body_iterator
            await anext(first)
            second = (await gateway_api._execute_stream(request, key, '')).body_iterator
            error = ''.join([chunk async for chunk in second])
            self.assertIn('额度', error)
            self.assertEqual(calls, [self.aid])
            await first.aclose()
            response = await gateway_api._execute_nonstream(request, key, '')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(calls, [self.aid, self.aid])
            self.assertEqual(platform_db.user_totals(self.uid)['total_spent_od'], 0.000012)
            with db.db() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM gateway_charge_holds').fetchone()[0], 0)

        with patch.object(gateway_api, '_stream_ide_bridge', upstream):
            asyncio.run(check())

    def test_profile_and_gateway_form(self):
        # Do not enter TestClient as a context manager: startup schedules real jobs.
        client = TestClient(main.app)
        self.addCleanup(client.close)
        result = client.post('/api/auth/login', json={'username': self.admin['username'], 'password': self.password})
        self.assertEqual(result.status_code, 200)
        previous = db.load_settings()
        result = client.put('/api/settings', json={'gateway': {'api_prefix': '/demo/v1'}})
        self.assertEqual(result.status_code, 200)
        settings = db.load_settings()
        self.assertEqual(settings['gateway']['api_prefix'], '/demo/v1')
        self.assertEqual(settings['auth'], previous['auth'])
        result = client.patch('/api/auth/profile', json={'current_password': self.password, 'new_password': secrets.token_urlsafe(18)})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(client.get('/api/auth/me').json()['authenticated'])
        with db.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 1)

    def test_spa_routes(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        for path in ('/accounts', '/profile', '/keys', '/admin/users'):
            res = client.get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertIn('text/html', res.headers.get('content-type', ''))
        self.assertEqual(client.get('/not-a-real-route-xyz').status_code, 404)
