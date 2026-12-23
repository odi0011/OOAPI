import unittest
from unittest.mock import patch

from app import chat, db, login

NODE = 'http://127.0.0.1:3128'
PROFILE = {'proxy_id': 'test'}
SETTINGS = {'proxies': [{'id': 'test', 'url': NODE}]}


class ProxyPolicy(unittest.TestCase):
    def test_invalid_routes_stop_before_network(self):
        settings = {'proxies': db._normalize_proxy_pool([dict(SETTINGS['proxies'][0], enabled=False)])}
        with patch.object(db, 'load_settings', return_value=settings), patch.object(chat, '_client') as client:
            for profile in [PROFILE, {'proxy_id': 'missing'}, {'proxy_mode': 'custom'}]:
                with self.assertRaises(chat.ChatError):
                    chat._proxy_for('newapi', profile)
                with self.assertRaises(login.LoginError):
                    login._login_proxy_for('newapi', profile)
                with self.assertRaises(chat.ChatError):
                    chat._official_proxy({'profile': profile})
            client.assert_not_called()

    @patch.object(db, 'load_settings', return_value=SETTINGS)
    def test_relay_validation(self, _):
        with patch.object(chat.providers, '_parse_relay_base', return_value='https://example.org'), patch.object(chat, '_client') as client:
            client.return_value.__enter__.return_value.get.return_value.status_code = 401
            with self.assertRaises(chat.ChatError):
                chat.validate_relay_key('newapi', '', 'fixture-key', proxy_profile=PROFILE)
            client.assert_called_once_with(20.0, NODE, relay=True)

    def test_empty_job_route_cannot_clear_proxy(self):
        with chat.job_transport(None, 5), patch.object(chat.httpx, 'Client') as client:
            chat._client(proxy=NODE, relay=True)
            self.assertEqual(client.call_args.kwargs['proxy'], NODE)

    def test_login_rejects_deleted_node(self):
        with patch.object(db, 'load_settings', return_value={'proxies': []}), patch.object(login, '_login_newapi') as send, patch.object(login, '_normalize_relay_base', return_value='https://example.org'):
            with self.assertRaises(login.LoginError):
                login.relay_login('newapi', '', 'test', 'example', proxy_id='deleted')
            send.assert_not_called()

    def test_password_relogin_requires_route_before_authentication(self):
        base = 'https://example.org'
        account = {'app': 'newapi', 'profile': dict(PROFILE, base_url=base)}
        with patch.object(db, 'list_accounts', return_value=[account]), patch.object(login, '_normalize_relay_base', return_value=base), patch.object(login, '_login_newapi') as send:
            with self.assertRaises(login.LoginError):
                login.relay_login('newapi', base, 'test', 'example')
            send.assert_not_called()
