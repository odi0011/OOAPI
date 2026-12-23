import unittest
from unittest.mock import patch
import httpx
from app import relay_http as dns


class RelayDNS(unittest.TestCase):
    def setUp(self):
        dns._cache.clear()
        self.addCleanup(dns._cache.clear)
        local = patch.object(dns.socket, 'getaddrinfo', side_effect=AssertionError('local DNS'))
        local.start()
        self.addCleanup(local.stop)
        self.client = self.enterContext(patch.object(httpx, 'Client'))
        self.get = self.client.return_value.__enter__.return_value.get
        self.node = 'http://127.0.0.1:10809'

    def answer(self, ip):
        return httpx.Response(200, request=httpx.Request('GET', 'https://example.com'),
                              json={'Status': 0, 'Answer': [{'type': 1, 'TTL': 30, 'data': ip}]})

    def test_proxy_scoped_cache(self):
        self.get.return_value = self.answer('1.1.1.1')
        for proxy in [self.node, self.node, 'http://127.0.0.1:10810']:
            request = httpx.Request('GET', 'https://example.com/private')
            dns.request_hooks(proxy)['request'][0](request)
            self.assertEqual(request.url.host, 'example.com')
            self.assertEqual(self.client.call_args.kwargs['proxy'], proxy)
        self.assertEqual(self.get.call_count, 4)

    def test_failure_is_terminal(self):
        self.get.side_effect = httpx.ConnectTimeout('timeout')
        with self.assertRaises(ValueError):
            dns.public_address('example.com', self.node)

    def test_mixed_private_rejected(self):
        self.get.side_effect = [self.answer('1.1.1.1'), self.answer('127.0.0.1')]
        with self.assertRaises(ValueError):
            dns.public_address('example.com', self.node)
