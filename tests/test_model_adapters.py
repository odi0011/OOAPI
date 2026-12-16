import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import auth, db, gateway_db, gateway_protocols, main, model_registry as registry, platform_db, pricing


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
        self.assertIn('function_call', gateway_protocols.stream_end_chunks('openai_responses', 'id', 'deepseek-flash', '', {'prompt_tokens': 1}, 0, tool_calls=list(calls.values()))[0] + ''.join(gateway_protocols.stream_end_chunks('openai_responses', 'id', 'deepseek-flash', '', {}, 0, tool_calls=list(calls.values()))))
        self.assertIn('"tool_use"', ''.join(gateway_protocols.stream_end_chunks('claude', 'id', 'deepseek-flash', '', {}, 0, tool_calls=list(calls.values()))))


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
                    with client.websocket_connect('/api/ws/wallet') as ws:
                        initial = ws.receive_json()
                        self.assertEqual(initial['type'], 'wallet')
                        platform_db.adjust_user_balance(res.json()['user']['id'], 12.5, operator_name='socket-owner')
                        pushed = ws.receive_json()
                        self.assertEqual(pushed['type'], 'wallet')
                        self.assertEqual(pushed['balance_od'], 12.5)
                    client.cookies.clear()
                    with self.assertRaises(WebSocketDisconnect) as closed:
                        with client.websocket_connect('/api/ws/wallet'):
                            pass
                    self.assertEqual(closed.exception.code, 4401)
                finally:
                    client.close()
