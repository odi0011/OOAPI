import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import auth, chat, db, gateway_api, gateway_db, gateway_protocols, gateway_router, platform_db, pricing, qoder_limits, service


class QoderRoutesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'test.db'))
        self.enterContext(patch.object(chat, '_models_cache', {}))
        self.enterContext(patch.object(gateway_router, 'health_tracker', gateway_router.HealthTracker()))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({
            'test_rule': {'test_type': 'model'},
            'proxies': [{'id': 'px_test', 'region': '美国', 'url': 'http://127.0.0.1:10809',
                         'port': 10809, 'enabled': True}],
        })
        self.aid = db.create_account('qoder_global', 'test', {}, {
            'region': 'global', 'selected_model': 'dfmodel', 'proxy_id': 'px_test',
        })

    def test_no_replay_or_double_cooldown(self):
        nested = {'code': '10605', 'message': json.dumps({'isQueued': True, 'queueType': 'p4', 'retryAfterSeconds': 2100})}
        outer = {'statusCodeValue': 403, 'body': json.dumps({'code': '403', 'message': json.dumps(nested)})}
        calls = []

        def respond(request):
            calls.append(request.method)
            return httpx.Response(200, text='event: error\ndata: ' + json.dumps(outer) + '\n\n')

        def client(*args):
            return httpx.Client(transport=httpx.MockTransport(respond))

        with patch.object(chat, '_client', client), patch.object(chat, '_qoder_cosy'), patch.object(chat, '_qoder_encode', return_value=b''):
            run = service.run_account_job(self.aid, 'test', 'schedule')
            self.assertEqual(run['result'], 'QUEUED')
            self.assertEqual(run['details']['retry_after_sec'], 2100)
            self.assertIsNone(db.get_cooldown(self.aid))
            self.assertEqual(service.run_account_job(self.aid, 'test')['result'], 'COOLDOWN')
            self.assertEqual(calls, ['POST'])
            self.assertEqual(len(db.recent_runs([self.aid])[self.aid]), 1)

    def test_per_variant_pause_and_resume(self):
        import time
        from app.main import resume_model, HTTPException
        other = db.create_account("trae", "other", {}, {})
        start = time.time()
        until = db.cool_on_error(self.aid, "dfmodel", chat.ChatError("HTTP 429"))
        self.assertTrue(start+1799 <= until <= time.time()+1801)
        self.assertFalse(db.active_model_holds(other))
        self.assertIsNone(db.model_backoff(self.aid, "other"))
        with patch.object(chat, "chat_stream_for_account") as send:
            self.assertEqual(service.run_account_job(self.aid, "test")["result"], "COOLDOWN")
            send.assert_not_called()
        body = dict(model="dfmodel", until=until)
        with self.assertRaises(HTTPException) as err:
            resume_model(self.aid, body, {"role":"viewer"})
        self.assertEqual(err.exception.status_code, 403)
        admin = dict(role="superadmin", id=None, username="test")
        with self.assertRaises(HTTPException) as stale:
            resume_model(self.aid, dict(body, until=until-1), admin)
        self.assertEqual(stale.exception.status_code, 409)
        self.assertTrue(resume_model(self.aid, body, admin)["ok"])
        self.assertFalse(db.active_model_holds(self.aid))
        for code in ("BUSY","QUEUED","COOLDOWN","FORBIDDEN"):
            self.assertIsNone(db.cool_on_error(other, "m", chat.ChatError("test",result=code)))
        self.assertTrue(db.cool_on_error(other, "m", chat.ChatError("insufficient_quota")))
        with patch("app.db.time.time", return_value=start+1810):
            self.assertFalse(db.active_model_holds(other))

    def test_check_pauses_only_actual_model(self):
        with patch.object(chat, "chat_stream_for_account", side_effect=chat.ChatError("HTTP 429")):
            service.run_account_job(self.aid, "test")
        self.assertIn("dfmodel", db.active_model_holds(self.aid))
        self.assertIsNone(db.get_cooldown(self.aid))

    def test_relay_billing_403_only_cools_failed_variant(self):
        import time
        from app.gateway_errors import public_error

        def reject(body):
            transport = httpx.MockTransport(lambda req: httpx.Response(
                403, json=body, headers={"Retry-After": "120"}))
            with patch.object(chat, "_client", return_value=httpx.Client(transport=transport)):
                with self.assertRaises(chat.ChatError) as err:
                    list(chat._stream_openai_sse("https://example.invalid/chat", {}, {}, None, relay=True))
                return err.exception

        for i, body in enumerate((
            {"error": {"type": "billing_error", "message": "insufficient balance"}},
            {"code": "INSUFFICIENT_BALANCE", "message": "Insufficient account balance"},
        )):
            err = reject(body)
            self.assertEqual(err.result, "NO_ENTITLEMENT")
            self.assertFalse(db.note_chat_auth_error(self.aid, err))
            until = db.cool_on_error(self.aid, f"model-{i}", err)
            self.assertAlmostEqual(until - time.time(), 120, delta=3)
        self.assertIsNone(db.model_backoff(self.aid, "other"))
        mapped = gateway_router.GatewayError("上游余额不足（HTTP 403）",
                                              status_code=403, code="upstream_balance")
        self.assertTrue(db.cool_on_error(self.aid, "native", mapped))
        self.assertEqual(public_error(403, "upstream_balance")[0], 503)
        self.assertEqual(public_error(402, "upstream_quota")[0], 503)
        self.assertEqual(public_error(402, "insufficient_balance")[0], 402)
        for body in ({"error": {"type": "permission_denied", "message": "insufficient balance"}},
                     {"message": "insufficient balance"},
                     {"code": "11128", "message": "insufficient balance"}):
            self.assertIsNone(db.cool_on_error(self.aid, "other", reject(body)))

    def test_upstream_error_frame(self):
        for code, status in (("rate_limit_error",429),("insufficient_quota",402)):
            with self.assertRaises(gateway_router.GatewayError) as err:
                gateway_api._check_frame({"error":{"type":code}})
            self.assertEqual(err.exception.status_code, status)
        gateway_api._check_frame({"choices":[{"delta":{"content":"HTTP 429"}}]})
        self.assertFalse(db.cool_on_error(self.aid, "m", gateway_router.GatewayError(
            "quota exceeded", status_code=403)))

    def test_classification(self):
        self.assertIsNone(qoder_limits.classify({'isQueued': False, 'choices': [{'delta': {'content': '10605'}}]}))
        self.assertEqual(qoder_limits.classify({'code': 112}, 403).result, 'NO_ENTITLEMENT')
        self.assertEqual(qoder_limits.classify({}, 429, '7200').details['retry_after_sec'], 7200)
        self.assertEqual(qoder_limits.classify({'isQueued': False}, 403).result, 'FORBIDDEN')

    def test_exact_mapping_and_failover(self):
        uid = auth.register_user('tester', 'isolated-demo')['id']
        aid = db.create_account('workbuddy', 'second', {}, {})
        gid = gateway_db.create_group({'name': 'pool', 'members': [
            {'account_id': self.aid, 'priority': 10, 'model_routes': {'flash': 'dfmodel'}},
            {'account_id': aid, 'model_routes': {'flash': 'ds-flash', 'pro': 'ds-pro'}},
        ]})['id']
        self.assertEqual([m['account_id'] for m in gateway_router.select_candidates(gid, model='pro')], [aid])
        self.assertEqual(pricing.request_tariff(gid,'pro',None)['factor'],1)
        key, _ = gateway_db.create_gateway_key(uid, {'name': 'demo', 'group_id': gid})
        key['group_strategy'] = 'smart'
        called = []

        async def mock(account_id, request):
            called.append(request.model)
            if account_id == self.aid:
                raise gateway_router.GatewayError('排队', status_code=429)
            yield {'type': 'delta', 'text': 'ok'}

        async def run():
            req = gateway_protocols.parse_openai_chat({'model': 'flash', 'messages': [{'role': 'user', 'content': 'hi'}]})
            with patch.object(gateway_api, '_stream_ide_bridge', mock):
                response = await gateway_api._execute_stream(req, key, '')
                content = ''.join([part async for part in response.body_iterator])
            self.assertIn('"model": "flash"', content)
            self.assertIn('[DONE]', content)
            self.assertEqual(called, ['dfmodel', 'ds-flash'])
            self.assertEqual(len(gateway_db.list_usage_logs(user_id=uid)), 1)

        asyncio.run(run())
        db.defer_model(self.aid, 'QUEUED', '排队', 0, 0)
        self.assertEqual([m['account_id'] for m in gateway_router.select_candidates(gid, model='flash')], [aid])

    def test_cached_tokens_are_not_billed_twice(self):
        rates = {'input_per_m': 1, 'output_per_m': 4, 'cache_read_per_m': 0.1}
        self.assertEqual(float(pricing._calc_tokens_od(rates, prompt_tokens=1000000, cache_read_tokens=100000)), 0.91)

    def test_qoder_per_model_backoff_isolation(self):
        import time
        gid = gateway_db.create_group({'name': 'qoder-pool', 'members': [{'account_id': self.aid}]})['id']
        cache = {self.aid: (time.time(), [
            {'id': 'dfmodel', 'name': 'DeepSeek-Flash'},
            {'id': 'qfmodel', 'name': 'Qwen3.8-Flash'},
        ])}
        with patch.object(chat, '_models_cache', cache):
            # Model-specific backoff only cools dfmodel, not qfmodel
            db.defer_model(self.aid, 'NO_ENTITLEMENT', '当前模型无权益', 60, 0, model='dfmodel')
            with self.assertRaises(gateway_router.GatewayError) as err:
                gateway_router.select_candidates(gid, model='deepseek-flash')
            self.assertEqual(err.exception.code, 'group_cooling')
            other = gateway_router.select_candidates(gid, model='qwen3.8-flash')
            self.assertEqual([(m['account_id'], m['upstream_model']) for m in other], [(self.aid, 'qfmodel')])
            # Account-wide auth failure still cools all models
            db.defer_model(self.aid, 'AUTH_EXPIRED', '登录失效', 60, 0, model='dfmodel')
            with self.assertRaises(gateway_router.GatewayError) as err2:
                gateway_router.select_candidates(gid, model='qwen3.8-flash')
            self.assertEqual(err2.exception.code, 'group_cooling')
