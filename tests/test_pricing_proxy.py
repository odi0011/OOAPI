import unittest
from unittest.mock import patch

from app import pricing


class PricingProxy(unittest.TestCase):
    def test_no_direct_retry(self):
        node = 'http://127.0.0.1:3128'
        with patch.object(pricing.db, 'load_settings', return_value={'international_proxy': node}), \
             patch.object(pricing, '_fetch_litellm', side_effect=TimeoutError) as first, \
             patch.object(pricing, '_fetch_openrouter', side_effect=TimeoutError) as second:
            with self.assertRaises(RuntimeError):
                pricing.sync_official_prices('both')
            first.assert_called_once_with(node)
            second.assert_called_once_with(node)
