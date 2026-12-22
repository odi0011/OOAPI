import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import chat, db, gateway_api as api, gateway_db, gateway_router as router, platform_db, pricing


class CandidateDiversity(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(router, 'health_tracker', router.HealthTracker()))
        self.enterContext(patch.object(platform_db, 'list_group_unified_prices', return_value={}))
        self.enterContext(patch.object(pricing, '_account_cached_models_map', return_value={}))
        self.enterContext(patch.object(pricing, 'resolve_model_price', return_value={}))
        self.enterContext(patch.object(platform_db, 'list_account_billings', return_value={}))

    def select(self, members, strategy='priority', attempts=3):
        self.enterContext(patch.object(db, 'load_settings', return_value={'gateway': {'max_failover_attempts': attempts}}))
        self.enterContext(patch.object(gateway_db, 'get_group', return_value=dict(
            enabled=True, strategy=strategy, members=members)))
        return router.select_candidates(1, model='model', scope=('claude', False, 'model', False))

    def test_candidate_limit_round_robins_apps(self):
        members = [
            dict(account_id=i, app='workbuddy', weight=100, priority=p, enabled=True, model_routes={'model': 'original'})
            for i, p in ((1, 10), (2, 9), (3, 8))
        ]
        members.append(dict(account_id=4, app='workbuddy_ai', weight=100, priority=1, enabled=True,
                            model_routes={'model': 'original'}))
        cands = self.select(members)
        self.assertEqual([c['account_id'] for c in cands], [1, 4, 2])

    def test_unknown_relay_kept_after_confirmed(self):
        members = [
            dict(account_id=1, app='workbuddy', weight=100, priority=1, enabled=True, model_routes={'model': 'original'}),
            dict(account_id=2, app='newapi', weight=100, priority=1, enabled=True, model_routes={}),
        ]
        with patch.object(chat, 'cached_model_ids', return_value=None):
            cands = self.select(members)
        self.assertEqual([c['account_id'] for c in cands], [1, 2])


class CrossAppFailover(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.candidates = [
            {'account_id': 1, 'app': 'workbuddy'},
            {'account_id': 2, 'app': 'workbuddy'},
            {'account_id': 3, 'app': 'codebuddy_ai'},
        ]
        self.secrets = {
            1: {'app': 'workbuddy'},
            2: {'app': 'workbuddy'},
            3: {'app': 'codebuddy_ai'},
        }
        self.enterContext(patch.object(api, '_candidates', AsyncMock(return_value=self.candidates)))
        self.enterContext(patch.object(api.db, 'load_settings', return_value={}))
        self.enterContext(patch.object(api.db, 'get_account_secret', side_effect=lambda aid: self.secrets[aid]))
        self.enterContext(patch.object(api.router, 'health_tracker', api.router.HealthTracker()))
        self.enterContext(patch.object(api, '_reserve', return_value=512))
        self.enterContext(patch.object(api.gateway_db, 'release_charge'))
        self.log = self.enterContext(patch.object(api.gateway_db, 'record_usage'))
        self.enterContext(patch.object(api.pricing, 'calculate_request_billing', return_value=dict(
            sale_cost_od=0, upstream_cost_od=0, profit_od=0, pricing_source='optimal', billing_mode='standard')))

    async def test_stream_terminal_rejection_switches_app(self):
        ids = []

        async def source(aid, req):
            ids.append(aid)
            if aid == 1:
                raise api.router.GatewayError('11128', status_code=400, code='policy_denied')
            yield {'type': 'delta', 'text': 'cross-app-ok'}

        req = api.proto.CanonicalRequest('claude', 'model', [], True)
        key = dict(id=1, user_id=1, group_id=1)
        with patch.object(api, '_stream_ide_bridge', source):
            res = await api._execute_stream(req, key, '')
            wire = ''.join([part async for part in res.body_iterator])
        self.assertEqual(ids, [1, 3])
        self.assertIn('cross-app-ok', wire)
        self.assertEqual(self.log.call_args.kwargs['status_code'], 200)

    async def test_nonstream_terminal_rejection_switches_app(self):
        ids = []

        async def source(aid, req):
            ids.append(aid)
            if aid == 1:
                raise api.router.GatewayError('truncated', status_code=422, code='incomplete_response')
            yield {'type': 'delta', 'text': 'cross-app-ok'}
            yield {'type': 'usage', 'usage': {'prompt_tokens': 5, 'completion_tokens': 2}}

        req = api.proto.CanonicalRequest('openai', 'model', [dict(role='user', content='hi')])
        key = dict(id=1, user_id=1, group_id=1)
        with patch.object(api, '_stream_ide_bridge', source):
            res = await api._execute_nonstream(req, key, '')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(ids, [1, 3])


class CooldownPolicy(unittest.TestCase):
    def test_retry_after_and_active_hold(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'panel.db'))
        db.init_db()
        gateway_db.ensure_tables()
        aid = db.create_account('workbuddy', 'wb', {}, {})
        now = time.time()
        until = db.cool_on_error(aid, 'm', chat.ChatError(
            '429', result='RATE_LIMITED', details={'retry_after_sec': 45}))
        self.assertTrue(now + 44 <= until <= now + 46)
        again = db.cool_on_error(aid, 'm', chat.ChatError(
            '429', result='RATE_LIMITED', details={'retry_after_sec': 900}))
        self.assertEqual(again, until)
        default = db.cool_on_error(aid, 'other', chat.ChatError('HTTP 429'))
        self.assertTrue(now + 1799 <= default <= time.time() + 1801)


class BridgeCooldownPropagation(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_propagates_retry_after(self):
        req = api.proto.CanonicalRequest('openai', 'm', [])

        def limited(*args, **kwargs):
            raise chat.ChatError('请求被限流（HTTP 429）', result='RATE_LIMITED',
                                 details={'retry_after_sec': 45})

        with patch.object(chat, 'chat_stream_for_account_messages', limited):
            with self.assertRaises(router.GatewayError) as error:
                await anext(api._stream_ide_bridge(1, req))
        self.assertEqual(error.exception.status_code, 429)
        self.assertEqual(error.exception.code, 'upstream_throttled')
        self.assertEqual(getattr(error.exception, 'retry_after', None), 45)
