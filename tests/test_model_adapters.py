import asyncio
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import (auth, chat, db, gateway_api, gateway_db, gateway_protocols, gateway_router, main,
                 model_registry as registry, platform_db, pricing)


class ModelAdaptersTest(unittest.TestCase):
    def test_deepseek_aliases_do_not_merge_other_generations(self):
        self.assertEqual(registry.canonical('deepseek-v4.1-flash'), 'deepseek-flash')
        self.assertEqual(registry.canonical('deepseek-v4-flash'), 'deepseek-flash')
        self.assertEqual(registry.canonical('deepseek-v4.1-flash-sg'), 'deepseek-flash')
        self.assertEqual(registry.canonical('deepseek-v4-pro'), 'deepseek-v4-pro')
        self.assertEqual(registry.canonical('deepseek-v3'), 'deepseek-v3')
        self.assertEqual(registry.canonical('deepseek-r1'), 'deepseek-r1')
        self.assertEqual(registry.canonical('openai/gpt-5.4'), 'gpt-5.4')
        self.assertEqual(registry.canonical('claude-sonnet-4.5'), 'claude-sonnet-4-5')
        self.assertEqual(registry.canonical('dfmodel', 'qoder_global', 'DeepSeek-Flash'), 'deepseek-flash')
        self.assertEqual(registry.canonical('qfmodel', 'qoder_global', 'Qwen3.8-Flash'), 'qwen3.8-flash')
        self.assertEqual(registry.vendor('deepseek-flash'), 'DeepSeek')
        self.assertNotEqual(registry.canonical('deepseek-chat'), 'deepseek-flash')

    def test_channel_aliases(self):
        native = 'deepseek/deepseek-v4.1-flash-1214-free'
        item = registry.catalog('newapi', [{'id':native}])['deepseek-flash']
        self.assertEqual(item['_native'], native)
        self.assertTrue(item['_channel']['free_variant'])
        self.assertEqual(registry.canonical('deepseek-v4-pro-official'), 'deepseek-v4-pro')
        self.assertEqual(registry.canonical('glm-54','dumate'), 'glm-5.4')
        self.assertNotEqual(registry.canonical('glm-54','other'), 'glm-5.4')
        self.assertEqual(registry.canonical('aws_claude_4.7_opus'), 'claude-opus-4-7')
        self.assertEqual(registry.vendor('nvidia/nemotron-3-nano'), 'NVIDIA')
        self.assertEqual(registry.canonical('deepseek-r1-free'), 'deepseek-r1-free')
        self.assertEqual(registry.canonical('deepseek-v3-0324'), 'deepseek-v3-0324')

    def test_catalog_dedupe_and_lowest_multiplier(self):
        rows = [
            {'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek-V4.1-Flash', 'multiplier': 0.11},
            {'id': 'deepseek-v4-flash', 'name': 'DeepSeek-V4-Flash', 'multiplier': 0.0},
            {'id': 'deepseek-v4-pro', 'name': 'DeepSeek-V4-Pro', 'multiplier': 0.5},
            {'id': 'auto', 'name': 'Auto', 'multiplier': 0},
        ]
        merged = registry.catalog('workbuddy', rows)
        self.assertEqual(set(merged), {'deepseek-flash', 'deepseek-v4-pro'})
        self.assertEqual(merged['deepseek-flash']['multiplier'], 0.0)
        self.assertEqual(merged['deepseek-flash']['_native'], 'deepseek-v4-flash')
        self.check = registry.directory([{'id': 1, 'name': 'dd', 'app': 'workbuddy'}], {1: rows})
        flash = next(x for x in self.check if x['model_id'] == 'deepseek-flash')
        self.assertEqual(flash['capability']['levels'], ['low', 'high', 'max'])
        self.assertEqual({a['native_id'] for a in flash['aliases']}, {'deepseek-v4.1-flash', 'deepseek-v4-flash'})
        custom = registry.directory([{'id': 1, 'name': 'dd', 'app': 'workbuddy'}], {},
                                    {1: {'deepseek-flash': 'native-flash', 'my-public': 'native-x'}})
        self.assertEqual({x['model_id'] for x in custom}, {'deepseek-flash', 'my-public'})
        self.assertEqual(next(x for x in custom if x['model_id'] == 'my-public')['aliases'][0]['native_id'], 'native-x')

    def test_thinking_levels(self):
        self.assertEqual(registry.reasoning_options('deepseek-flash', {'reasoning_effort': 'medium'}),
                         {'reasoning_effort': 'high'})
        self.assertEqual(registry.reasoning_options('deepseek-v4-pro', {'reasoning_effort': 'ultra'}),
                         {'reasoning_effort': 'max'})
        self.assertEqual(registry.reasoning_options('deepseek-flash', {'reasoning_effort': 'none'}),
                         {'thinking': {'type': 'disabled'}})
        self.assertEqual(registry.reasoning_options('deepseek-v4-pro', {'reasoning_effort': 'low'}),
                         {'reasoning_effort': 'low'})
        self.assertEqual(registry.capability('deepseek-v4-pro', 'qoder')['levels'], ['high', 'max'])
        with self.assertRaises(ValueError):
            registry.reasoning_options('deepseek-flash', {'reasoning_effort': 'tiny'})
        with self.assertRaises(ValueError):
            registry.reasoning_options('glm-5.3', {'reasoning_effort': 'low', 'thinking': {'type': 'disabled'}})
        with self.assertRaises(ValueError):
            registry.reasoning_options('deepseek-flash', {'thinking': 'off'})

    def test_tools_and_responses_roundtrip(self):
        good = [{'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'call_1', 'type': 'function',
                 'function': {'name': 'lookup', 'arguments': '{}'}}]}, {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'ok'}]
        gateway_protocols.validate_tools(good)
        with self.assertRaises(ValueError):
            gateway_protocols.validate_tools([good[0], {'role': 'tool', 'tool_call_id': 'other', 'content': 'ok'}])
        calls = {}
        gateway_protocols.merge_tool_deltas(calls, [{'index': 0, 'id': 'call_1', 'function': {'name': 'look'+'up', 'arguments': '{'}}])
        gateway_protocols.merge_tool_deltas(calls, [{'index': 0, 'function': {'arguments': '}'}}])
        self.assertEqual(calls[0]['function']['name'], 'lookup')
        self.assertEqual(calls[0]['function']['arguments'], '{}')
        req = gateway_protocols.parse_openai_responses({'model': 'deepseek-flash', 'input': [
            {'role': 'user', 'content': 'weather'}, {'type': 'function_call', 'call_id': 'c1', 'name': 'weather', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': 'c1', 'output': 'sunny'}], 'tools': [
            {'type': 'function', 'name': 'weather', 'parameters': {}}]})
        self.assertEqual(req.tools[0]['function']['name'], 'weather')
        gateway_protocols.validate_tools(req.messages)
        body = gateway_protocols.format_openai_chat('id', 'deepseek-flash', '', {'prompt_tokens': 1})
        self.assertEqual(body['choices'][0]['message']['content'], '')
        res = gateway_protocols.format_openai_responses('id', 'deepseek-flash', '', {'prompt_tokens': 1}, tool_calls=list(calls.values()))
        self.assertEqual(res['output'][0]['type'], 'function_call')
        self.assertEqual(res['output'][0]['call_id'], 'call_1')
        self.assertIn('function_call', gateway_protocols.stream_end_chunks('openai_responses', 'id', 'deepseek-flash', '', {'prompt_tokens': 1}, 0, tool_calls=list(calls.values()))[0] + ''.join(gateway_protocols.stream_end_chunks('openai_responses', 'id', 'deepseek-flash', '', {}, 0, tool_calls=list(calls.values()))))
        self.assertIn('"tool_use"', ''.join(gateway_protocols.stream_end_chunks('claude', 'id', 'deepseek-flash', '', {}, 0, tool_calls=list(calls.values()))))
        calls2 = {}
        gateway_protocols.merge_tool_deltas(calls2, [{'index': 0, 'function': {'name': 'lookup', 'arguments': '{'}}])
        self.assertTrue(calls2[0]['id'].startswith('call_'))

    def test_tool_choice_normalization_and_wb_mapping(self):
        self.assertEqual(gateway_protocols.normalize_tool_choice('required'), 'required')
        self.assertEqual(gateway_protocols.normalize_tool_choice({'type': 'function', 'name': 'lookup'}),
                         {'type': 'function', 'function': {'name': 'lookup'}})
        with self.assertRaises(ValueError):
            gateway_protocols.normalize_tool_choice({'type': 'function'})
        with self.assertRaises(ValueError):
            gateway_protocols.normalize_tool_choice('unknown')
        req = gateway_protocols.parse_openai_responses({
            'model': 'deepseek-flash', 'input': 'hi',
            'tools': [{'type': 'function', 'name': 'lookup', 'parameters': {}}],
            'tool_choice': {'type': 'function', 'name': 'lookup'},
        })
        self.assertEqual(req.tool_choice, {'type': 'function', 'function': {'name': 'lookup'}})
        claude = gateway_protocols.parse_claude_messages({
            'model': 'deepseek-flash', 'max_tokens': 32, 'messages': [{'role': 'user', 'content': 'hi'}],
            'tools': [{'name': 'lookup', 'input_schema': {}}], 'tool_choice': {'type': 'tool', 'name': 'lookup'},
        })
        self.assertEqual(claude.tool_choice, {'type': 'function', 'function': {'name': 'lookup'}})
        self.assertEqual(gateway_protocols.parse_claude_messages({
            'model': 'deepseek-flash', 'max_tokens': 32, 'messages': [{'role': 'user', 'content': 'hi'}],
            'tool_choice': {'type': 'any'},
        }).tool_choice, 'required')
        tools = [{'type': 'function', 'function': {'name': 'lookup'}}, {'type': 'function', 'function': {'name': 'other'}}]
        opts = chat._wb_chat_options({'tools': tools, 'tool_choice': {'type': 'function', 'function': {'name': 'lookup'}}})
        self.assertEqual(opts['tool_choice'], 'required')
        self.assertEqual([t['function']['name'] for t in opts['tools']], ['lookup'])
        self.assertEqual(tools[0]['function']['name'], 'lookup')
        self.assertNotIn('tool_choice', chat._wb_chat_options({'tool_choice': {'type': 'function'}}))
        self.assertEqual(gateway_protocols.format_openai_chat(
            'id', 'deepseek-flash', 'ok', {'prompt_tokens': 1}, reasoning_content='think')['choices'][0]['message']['reasoning_content'], 'think')


class WalletSocketTest(unittest.TestCase):
    def test_wallet_push_and_unauthorized(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'panel.db'):
                db.init_db(); gateway_db.ensure_tables(); platform_db.ensure_tables()
                db.save_settings({'auth': {'registration_enabled': True, 'require_email_verification': False}})
                auth.register_user('socket-owner', 'preview-pass')
                client = TestClient(main.app)
                try:
                    res = client.post('/api/auth/login', json={'username': 'socket-owner', 'password': 'preview-pass'})
                    self.assertEqual(res.status_code, 200)
                    with client.websocket_connect('/api/ws/wallet', headers={'origin': 'http://testserver'}) as ws:
                        initial = ws.receive_json()
                        self.assertEqual(initial['type'], 'wallet')
                        platform_db.adjust_user_balance(res.json()['user']['id'], 12.5, operator_name='socket-owner')
                        pushed = ws.receive_json()
                        # Caller activity shares this socket and may arrive before a balance change.
                        if pushed["type"] == "activity":
                            self.assertIsInstance(pushed["rows"], dict)
                            pushed = ws.receive_json()
                        self.assertEqual(pushed['type'], 'wallet')
                        self.assertEqual(pushed['balance_od'], 12.5)
                    for headers, code in (({'origin': 'https://evil.example'}, 4403),
                                          ({}, 4403)):
                        with self.assertRaises(WebSocketDisconnect) as closed:
                            with client.websocket_connect('/api/ws/wallet', headers=headers):
                                pass
                        self.assertEqual(closed.exception.code, code)
                    client.cookies.clear()
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        with client.websocket_connect('/api/ws/wallet', headers={'origin': 'http://testserver'}):
                            pass
                    self.assertEqual(closed.exception.code, 4401)
                finally:
                    client.close()


class GatewayToolsRoundtripTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=path, DB_PATH=path / 'panel.db'))
        self.enterContext(patch.object(gateway_router, 'health_tracker', gateway_router.HealthTracker()))
        self.enterContext(patch.object(chat, '_models_cache', {}))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({'auth': {'registration_enabled': True, 'require_email_verification': False}})
        self.password = secrets.token_urlsafe(18)
        self.admin = auth.register_user('tool-admin', self.password)
        self.uid = auth.register_user('tool-user', self.password)['id']
        self.aid = db.create_account('codebuddy_ai', 'demo', {}, {})
        self.gid = gateway_db.create_group({'name': 'tools', 'members': [
            {'account_id': self.aid, 'model_routes': {'deepseek-flash': 'deepseek-v4.1-flash'}},
        ]})['id']
        platform_db.adjust_user_balance(self.uid, 5)
        self.key, self.raw = gateway_db.create_gateway_key(self.uid, {'group_id': self.gid, 'name': 'tools'})
        self.key['group_strategy'] = 'smart'

    def info(self, model='deepseek-flash'):
        return gateway_router.validate_gateway_request(self.raw, client_ip='127.0.0.1', model=model)

    @staticmethod
    async def upstream(aid, req):
        yield {'type': 'reasoning', 'text': 'thinking '}
        yield {'type': 'tool_calls', 'calls': [{'index': 0, 'id': 'call_1', 'type': 'function',
                                                'function': {'name': 'lookup', 'arguments': '{"code":'}}]}
        yield {'type': 'tool_calls', 'calls': [{'index': 0, 'function': {'arguments': '"xyz"}'}}]}
        yield {'type': 'usage', 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}

    def run_request(self, req):
        req.extra = {}
        async def run():
            with patch.object(gateway_api, '_stream_ide_bridge', self.upstream):
                response = await gateway_api._execute_nonstream(req, self.info(), '127.0.0.1')
                return response.status_code, json.loads(response.body)
        return asyncio.run(run())

    def test_openai_responses_and_claude_tool_roundtrip(self):
        chat_req = gateway_protocols.parse_openai_chat({
            'model': 'deepseek-flash', 'messages': [{'role': 'user', 'content': 'lookup xyz'}],
            'tools': [{'type': 'function', 'function': {'name': 'lookup', 'parameters': {}}}],
            'tool_choice': {'type': 'function', 'function': {'name': 'lookup'}},
        })
        status, body = self.run_request(chat_req)
        self.assertEqual(status, 200)
        message = body['choices'][0]['message']
        self.assertEqual(body['choices'][0]['finish_reason'], 'tool_calls')
        self.assertEqual(message['reasoning_content'], 'thinking ')
        self.assertEqual(message['tool_calls'][0]['id'], 'call_1')
        self.assertEqual(message['tool_calls'][0]['function']['arguments'], '{"code":"xyz"}')

        responses_req = gateway_protocols.parse_openai_responses({
            'model': 'deepseek-flash', 'input': 'lookup xyz',
            'tools': [{'type': 'function', 'name': 'lookup', 'parameters': {}}],
            'tool_choice': {'type': 'function', 'name': 'lookup'},
        })
        status, body = self.run_request(responses_req)
        self.assertEqual(status, 200)
        self.assertEqual(body['output'][0]['type'], 'reasoning')
        self.assertEqual(body['output'][0]['summary'][0]['text'], 'thinking ')
        call_item = next(item for item in body['output'] if item['type'] == 'function_call')
        self.assertEqual(call_item['call_id'], 'call_1')

        claude_req = gateway_protocols.parse_claude_messages({
            'model': 'deepseek-flash', 'max_tokens': 64,
            'messages': [{'role': 'user', 'content': 'lookup xyz'}],
            'tools': [{'name': 'lookup', 'input_schema': {}}],
            'tool_choice': {'type': 'tool', 'name': 'lookup'},
        })
        status, body = self.run_request(claude_req)
        self.assertEqual(status, 200)
        self.assertEqual(body['stop_reason'], 'tool_use')
        self.assertEqual(body['content'][0], {'type': 'thinking', 'thinking': 'thinking '})
        tool_block = next(block for block in body['content'] if block['type'] == 'tool_use')
        self.assertEqual(tool_block['name'], 'lookup')

    def test_adapters_include_routes_without_cache(self):
        token = auth.create_session(self.admin['id'])
        client = TestClient(main.app)
        try:
            client.cookies.set(auth.COOKIE_NAME, token)
            res = client.get('/api/pricing/adapters')
            self.assertEqual(res.status_code, 200)
            items = {x['model_id']: x for x in res.json()['items']}
            item = items['deepseek-flash']
            self.assertEqual(item['capability']['levels'], ['low', 'high', 'max'])
            self.assertTrue(any(a['account_id'] == self.aid and a['native_id'] == 'deepseek-v4.1-flash'
                                for a in item['aliases']))
            with patch.object(chat, 'fetch_models_for_account', side_effect=chat.ChatError('offline')) as fetch:
                res = client.get('/api/pricing/adapters?refresh=true')
                self.assertEqual(res.status_code, 200)
                self.assertTrue(fetch.called)
                self.assertIn('deepseek-flash', {x['model_id'] for x in res.json()['items']})
        finally:
            client.close()
            auth.delete_session(token)

    def test_reasoning_only_is_not_billed(self):
        async def reasoning_only(aid, req):
            yield {'type': 'reasoning', 'text': 'only thought'}
            yield {'type': 'usage', 'usage': {'prompt_tokens': 4, 'completion_tokens': 3}}
        req = gateway_protocols.parse_openai_chat({'model': 'deepseek-flash', 'messages': [{'role': 'user', 'content': 'think'}], 'max_tokens': 8})
        async def run():
            with patch.object(gateway_api, '_stream_ide_bridge', reasoning_only):
                response = await gateway_api._execute_nonstream(req, self.info(), '127.0.0.1')
                body = json.loads(response.body)
                req.stream = True
                streamed = await gateway_api._execute_stream(req, self.info(), '127.0.0.1')
                content = ''.join([part async for part in streamed.body_iterator])
                return response.status_code, body, content
        status, body, content = asyncio.run(run())
        self.assertEqual(status, 502)
        self.assertIn('未扣费', body['error']['message'])
        self.assertIn('only thought', content)
        self.assertNotIn('[DONE]', content)
        self.assertEqual([r['cost_od'] for r in gateway_db.list_usage_logs()[:2]], [0,0])

    def test_stream_reasoning_and_tools(self):
        req = gateway_protocols.parse_openai_chat({
            'model': 'deepseek-flash', 'messages': [{'role': 'user', 'content': 'lookup xyz'}],
            'stream': True, 'tools': [{'type': 'function', 'function': {'name': 'lookup', 'parameters': {}}}],
        })
        req.extra = {'reasoning_effort': 'low'}
        async def run():
            with patch.object(gateway_api, '_stream_ide_bridge', self.upstream):
                response = await gateway_api._execute_stream(req, self.info(), '127.0.0.1')
                return ''.join([part async for part in response.body_iterator])
        content = asyncio.run(run())
        self.assertIn('"reasoning_content": "thinking "', content)
        self.assertIn('"tool_calls"', content)
        self.assertIn('"finish_reason": "tool_calls"', content)
        self.assertIn('[DONE]', content)
