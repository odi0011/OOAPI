import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app import chat, db, gateway_api as api, gateway_db, gateway_router as router, platform_db, pricing


class CandidateDiversity(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(router, 'health_tracker', router.HealthTracker()))
        self.enterContext(patch.object(pricing, '_account_cached_models_map', return_value={}))
        self.enterContext(patch.object(pricing, 'resolve_model_price', return_value={}))

    def select(self, members, strategy='priority', attempts=3, **kwargs):
        self.enterContext(patch.object(db, 'load_settings', return_value={'gateway': {'max_failover_attempts': attempts}}))
        self.enterContext(patch.object(gateway_db, 'get_group', return_value=dict(
            enabled=True, strategy=strategy, members=members)))
        return router.select_candidates(1, model='model', scope=('claude', False, 'model', False), **kwargs)

    def test_all_accounts_kept_without_attempt_cap(self):
        members = [
            dict(account_id=i, app='workbuddy', weight=100, priority=p, enabled=True, model_routes={'model': 'original'})
            for i, p in ((1, 10), (2, 9), (3, 8))
        ]
        members.append(dict(account_id=4, app='workbuddy_ai', weight=100, priority=1, enabled=True,
                            model_routes={'model': 'original'}))
        cands = self.select(members, attempts=1)
        self.assertEqual([c['account_id'] for c in cands], [1, 4, 2, 3])

    def test_random_shuffles_apps_after_best_first(self):
        members = [
            dict(account_id=1, app='workbuddy', weight=100, priority=10, enabled=True, model_routes={'model': 'original'}),
            dict(account_id=2, app='codebuddy_ai', weight=100, priority=9, enabled=True, model_routes={'model': 'original'}),
            dict(account_id=3, app='trae', weight=100, priority=8, enabled=True, model_routes={'model': 'original'}),
            dict(account_id=4, app='newapi', weight=100, priority=7, enabled=True, model_routes={'model': 'original'}),
        ]
        with patch.object(router.random, 'shuffle', side_effect=lambda seq: seq.reverse()):
            cands = self.select(members)
        self.assertEqual([c['account_id'] for c in cands], [1, 4, 3, 2])

    def test_latest_health_prefers_healthy_and_deprioritizes_failed(self):
        members = [
            dict(account_id=1, app='workbuddy', weight=100, priority=10, enabled=True,
                 model_routes={'model': 'original'}, _health={'state': 'unhealthy'}),
            dict(account_id=2, app='codebuddy_ai', weight=100, priority=9, enabled=True,
                 model_routes={'model': 'original'}, _health={'state': 'healthy'}),
            dict(account_id=3, app='workbuddy_ai', weight=100, priority=8, enabled=True,
                 model_routes={'model': 'original'}, _health={'state': 'unknown'}),
        ]
        cands = self.select(members)
        self.assertEqual([c['account_id'] for c in cands], [2, 3, 1])
        neutral = [
            dict(account_id=1, app='workbuddy', weight=100, priority=10, enabled=True,
                 model_routes={'model': 'original'}, _health={'state': 'unknown', 'monitored': False}),
            dict(account_id=2, app='codebuddy_ai', weight=100, priority=9, enabled=True,
                 model_routes={'model': 'original'}, _health={'state': 'healthy'}),
        ]
        self.assertEqual([c['account_id'] for c in self.select(neutral)][0], 1)

    def test_affinity_overrides_rule_and_mode(self):
        from app import route_modes
        members = [
            dict(account_id=1, app='workbuddy', weight=100, priority=10, enabled=True, model_routes={'model': 'original'}),
            dict(account_id=2, app='workbuddy_ai', weight=100, priority=9, enabled=True, model_routes={'model': 'original'}),
        ]
        self.assertEqual(self.select(members, affinity=2)[0]['account_id'], 2)
        with patch.object(route_modes,'samples',return_value={}):
            self.assertEqual(self.select(members, affinity=2, key_prefs={'model': 'price'})[0]['account_id'], 2)

    def test_unknown_relay_kept_after_confirmed_even_with_higher_priority(self):
        members = [
            dict(account_id=1, app='workbuddy', weight=100, priority=1, enabled=True, model_routes={'model': 'original'}),
            dict(account_id=2, app='newapi', weight=100, priority=100, enabled=True, model_routes={}),
            dict(account_id=3, app='trae', weight=100, priority=1, enabled=True, model_routes={'model': 'original'}),
        ]
        with patch.object(chat, 'cached_model_ids', return_value=None):
            cands = self.select(members, strategy='priority')
        self.assertEqual({c['account_id'] for c in cands[:2]}, {1, 3})
        self.assertEqual(cands[-1]['account_id'], 2)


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
        self.auth_hold = self.enterContext(patch.object(api.db, 'note_chat_auth_error',
            side_effect=lambda aid, error: error.status_code == 401))
        self.log = self.enterContext(patch.object(api.gateway_db, 'record_usage'))
        self.enterContext(patch.object(api.pricing, 'calculate_request_billing', return_value=dict(
            sale_cost_od=0, upstream_cost_od=0, profit_od=0, pricing_source='optimal', billing_mode='standard')))

    async def test_stream_terminal_rejection_switches_account_before_app(self):
        ids = []

        async def source(aid, req):
            ids.append(aid)
            if aid == 1:
                raise api.router.GatewayError('auth failed', status_code=401, code='upstream_auth')
            yield {'type': 'delta', 'text': 'same-app-ok'}

        req = api.proto.CanonicalRequest('claude', 'model', [], True)
        key = dict(id=1, user_id=1, group_id=1)
        with patch.object(api, '_stream_ide_bridge', source):
            res = await api._execute_stream(req, key, '')
            wire = ''.join([part async for part in res.body_iterator])
        self.assertEqual(ids, [1, 2])
        self.auth_hold.assert_called_once()
        self.assertEqual(self.auth_hold.call_args.args[0], 1)
        self.assertEqual(self.auth_hold.call_args.args[1].status_code, 401)
        self.assertIn('same-app-ok', wire)
        self.assertEqual(self.log.call_args.kwargs['status_code'], 200)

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

    async def test_nonstream_terminal_rejection_switches_account_not_app(self):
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
        self.assertEqual(ids, [1, 2])


class RelayFailover(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secret = {'id': 1, 'app': 'newapi', 'credential': {}, 'profile': {}}
        self.candidates = [
            {'id': 'k1', 'key': 'bad-key', 'base_url': 'https://relay.test', 'headers': {}},
            {'id': 'k2', 'key': 'good-key', 'base_url': 'https://relay.test', 'headers': {}},
        ]
        self.req = api.proto.CanonicalRequest('openai', 'model', [{'role': 'user', 'content': 'hi'}])

    async def test_nonstream_uses_next_key_and_propagates_retry_after(self):
        calls = []

        def handler(request):
            calls.append(request.headers['authorization'])
            if len(calls) == 1:
                return httpx.Response(429, headers={'Retry-After': '45'}, json={'error': {'message': 'limited'}})
            return httpx.Response(200, json={
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 5, 'completion_tokens': 2},
            })

        with patch.object(chat, 'relay_route_candidates', return_value=self.candidates), patch.object(
                api.router, 'get_async_client',
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler))):
            text, _, finish, usage, _ = await api._call_relay_nonstream(self.secret, self.req, {}, 10)
        self.assertEqual(calls, ['Bearer bad-key', 'Bearer good-key'])
        self.assertEqual((text, finish, usage['prompt_tokens'], usage['completion_tokens']), ('ok', 'stop', 5, 2))

        calls.clear()
        def first_unauthorized(request):
            calls.append(request.headers['authorization'])
            if len(calls) == 1:
                return httpx.Response(401, json={'error': {'message': 'bad key'}})
            return httpx.Response(200, json={
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'ok'}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 5, 'completion_tokens': 2},
            })

        with patch.object(chat, 'relay_route_candidates', return_value=self.candidates), patch.object(
                api.router, 'get_async_client',
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(first_unauthorized))):
            text, _, _, _, _ = await api._call_relay_nonstream(self.secret, self.req, {}, 10)
        self.assertEqual(calls, ['Bearer bad-key', 'Bearer good-key'])
        self.assertEqual(text, 'ok')

        calls.clear()
        def all_limited(request):
            calls.append(request.headers['authorization'])
            return httpx.Response(429, headers={'Retry-After': '30'}, json={'error': {'message': 'limited'}})
        with patch.object(chat, 'relay_route_candidates', return_value=self.candidates), patch.object(
                api.router, 'get_async_client',
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(all_limited))):
            with self.assertRaises(api.router.GatewayError) as error2:
                await api._call_relay_nonstream(self.secret, self.req, {}, 10)
        self.assertEqual(calls, ['Bearer bad-key', 'Bearer good-key'])
        self.assertEqual(getattr(error2.exception, 'retry_after', None), 30)

    async def test_stream_uses_next_key_and_propagates_retry_after(self):
        calls = []

        def handler(request):
            calls.append(request.headers['authorization'])
            if len(calls) == 1:
                return httpx.Response(429, headers={'Retry-After': '30'}, json={'error': {'message': 'limited'}})
            body = (b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n')
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=body)

        with patch.object(chat, 'relay_route_candidates', return_value=self.candidates), patch.object(
                api.router, 'get_async_client',
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler))):
            events = [event async for event in api._stream_relay(self.secret, self.req, {}, 10)]
        self.assertEqual(calls, ['Bearer bad-key', 'Bearer good-key'])
        self.assertTrue(any(e.get('type') == 'delta' and e.get('text') == 'ok' for e in events))

        calls.clear()
        def first_unauthorized(request):
            calls.append(request.headers['authorization'])
            if len(calls) == 1:
                return httpx.Response(401, json={'error': {'message': 'bad key'}})
            body = (b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                    b'data: [DONE]\n\n')
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=body)

        with patch.object(chat, 'relay_route_candidates', return_value=self.candidates), patch.object(
                api.router, 'get_async_client',
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(first_unauthorized))):
            events = [event async for event in api._stream_relay(self.secret, self.req, {}, 10)]
        self.assertEqual(calls, ['Bearer bad-key', 'Bearer good-key'])
        self.assertTrue(any(e.get('type') == 'delta' and e.get('text') == 'ok' for e in events))

        def all_limited(request):
            return httpx.Response(429, headers={'Retry-After': '25'}, json={'error': {'message': 'limited'}})
        with patch.object(chat, 'relay_route_candidates', return_value=self.candidates), patch.object(
                api.router, 'get_async_client',
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(all_limited))):
            with self.assertRaises(api.router.GatewayError) as error:
                async for _ in api._stream_relay(self.secret, self.req, {}, 10):
                    pass
        self.assertEqual(getattr(error.exception, 'retry_after', None), 25)

    async def test_relay_retry_after_persists_short_model_hold(self):
        import os
        from cryptography.fernet import Fernet
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        with patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'panel.db'), patch.dict(
                os.environ, {'ODAI_OPENAI_KEY_ENABLED': '1',
                             'ODAI_OPENAI_CREDENTIAL_KEY': Fernet.generate_key().decode()}):
            db.init_db()
            gateway_db.ensure_tables()
            aid = db.create_account('newapi', 'relay', {'base_url': 'https://relay.test'}, {'base_url': 'https://relay.test'})
            err = api.router.GatewayError('limited', status_code=429, code='upstream_retryable')
            err.retry_after = 45
            before = time.time()
            until = db.cool_on_error(aid, 'model', err)
            self.assertTrue(before + 44 <= until <= time.time() + 46)


class GroupHealthMetadata(unittest.TestCase):
    def test_latest_chat_test_health_and_disabled_monitor(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'panel.db'))
        db.init_db()
        gateway_db.ensure_tables()
        db.save_settings({'test_rule': {'test_type': 'model'}})
        aid = db.create_account('workbuddy', 'wb', {}, {})
        gid = gateway_db.create_group({'name': 'g', 'members': [{'account_id': aid}]})['id']
        member = gateway_db.get_group(gid)['members'][0]
        self.assertEqual(member['_health']['state'], 'unknown')
        db.insert_run(aid, 'chat', 'schedule', 'success', 'OK', 'ok', {}, 10)
        member = gateway_db.get_group(gid)['members'][0]
        self.assertEqual(member['_health']['state'], 'healthy')
        db.insert_run(aid, 'chat', 'schedule', 'failed', 'ERROR', 'bad', {}, 10)
        member = gateway_db.get_group(gid)['members'][0]
        self.assertEqual(member['_health']['state'], 'unhealthy')
        db.update_account(aid, enabled_test=False)
        member = gateway_db.get_group(gid)['members'][0]
        self.assertFalse(member['_health']['monitored'])
        self.assertEqual(member['_health']['state'], 'unknown')


class SessionSticky(unittest.TestCase):
    def test_key_level_session_without_header(self):
        req = api.proto.CanonicalRequest('openai', 'model', [], False)
        key = dict(user_id=1, id=2, group_id=3)
        self.assertEqual(api._session_key({}, key, req), (1, 2, 3, 'model', 'openai', None))
        explicit = api._session_key({'session_id': 'abc'}, key, req)
        self.assertEqual(explicit[:5], (1, 2, 3, 'model', 'openai'))
        self.assertIsNotNone(explicit[5])

    def test_weighted_rr_ignores_implicit_affinity_but_keeps_explicit_session(self):
        import asyncio
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'panel.db'))
        db.init_db()
        aid = db.create_account('workbuddy', 'fixture', {}, {})
        req = api.proto.CanonicalRequest('openai', 'model', [], False)
        members = [dict(account_id=aid, app='workbuddy', enabled=True, model_routes={'model': 'm'})]
        group = dict(enabled=True, members=members)
        for headers, expected_affinity in (({}, None), ({'session_id': 'abc'}, aid)):
            key = dict(user_id=1, id=2, group_id=3, group_strategy='weighted_rr')
            sid = api._session_key(headers, key, req)
            key['_session'] = sid
            with patch.object(api, '_sessions', {sid: (time.monotonic() + 100, aid)}), patch.object(
                    api.gateway_db, 'get_group', return_value=group), patch.object(
                    api.router, 'select_candidates', return_value=[]) as select:
                asyncio.run(api._candidates(req, key))
            self.assertEqual(select.call_args.kwargs.get('affinity'), expected_affinity)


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
        self.assertGreaterEqual(again, time.time() + 898)
        self.assertGreater(again, until)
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
