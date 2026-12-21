from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

from app import (chat, db, gateway_api, gateway_db, gateway_protocols, gateway_router as router,
                 model_registry, openai_provider, platform_db, pricing, route_modes)


class OfficialRouting(unittest.TestCase):
    """No filesystem, subscriptions, sockets, project credentials, or production state."""
    def setUp(self):
        self.native = 'gpt-native-fixture'
        self.public = 'test-alias'
        self.member = dict(account_id=21, app='openai', enabled=True, weight=1, priority=1,
                           model_routes={self.public: self.native})
        self.legacy = dict(account_id=22, app='newapi', enabled=True, weight=1, priority=1,
                           model_routes={self.public: 'legacy-native'})
        self.group = dict(enabled=True, strategy='priority', members=[self.member],
                          allowed_models=[self.public, 'ghost'])
        self.row = dict(model_id=self.native, input_per_m=4.0, output_per_m=10.0,
                        cache_read_per_m=1.0, cache_write_per_m=0.0, source='manual',
                        is_override=True)
        self.rates = {self.native: self.row}
        self.accounts = {}
        self.unified = {}
        self.revision = 'envelope-revision-fixture'
        self.cache = {21:(time.time(), [dict(id=self.native, _official_openai=True)], self.revision)}
        self.legacy_cache = {}
        self.enterContext(patch.object(chat, '_models_cache', self.legacy_cache))
        self.enterContext(patch.object(chat, '_official_models_cache', self.cache))
        self.gate = self.enterContext(patch.object(db, 'official_keys_enabled', return_value=True))
        self.enterContext(patch.object(db, 'official_credential_revision',
            side_effect=lambda aid: self.revision if aid == 21 and self.gate.return_value else None))
        self.enterContext(patch.object(db, 'load_settings', return_value={'gateway': {}}))
        self.enterContext(patch.object(router, 'health_tracker', router.HealthTracker()))
        self.enterContext(patch.object(gateway_db, 'get_group', return_value=self.group))
        self.lookup = self.enterContext(patch.object(gateway_db, 'get_model_price_row',
                                                     side_effect=self.rates.get))
        self.enterContext(patch.object(platform_db, 'list_account_billings', return_value=self.accounts))
        self.enterContext(patch.object(platform_db, 'list_group_unified_prices', return_value=self.unified))
        self.enterContext(patch.object(route_modes, 'samples', return_value={}))

    def select(self, protocol='openai', **kwargs):
        return router.select_candidates(1, model=self.public, scope=(protocol, False, self.public, False),
                                        **kwargs)

    def expect_error(self, code, **kwargs):
        with self.assertRaises(router.GatewayError) as caught:
            self.select(**kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_directory_missing_stale_empty_are_not_equivalent(self):
        self.cache.clear()
        self.expect_error('catalog_unavailable')
        self.cache[21] = (time.time() - chat.MODELS_TTL - 1, [dict(id=self.native, _official_openai=True)], self.revision)
        self.expect_error('catalog_unavailable')
        self.cache[21] = (time.time(), [], self.revision)
        self.expect_error('model_not_found')

    def test_group_mapping_does_not_expand_project_directory(self):
        self.cache[21] = (time.time(), [dict(id='other-model', _official_openai=True)], self.revision)
        self.expect_error('model_not_found')
        self.assertEqual(pricing.member_catalog(self.member), {})
        self.assertEqual(pricing.compute_group_model_catalog(1), [])
        self.assertEqual(route_modes.preview(1, {'ghost': 'speed'}, [], with_routes=False), [])

    def test_legacy_cache_entry_is_not_official_entitlement(self):
        self.cache.clear()
        self.legacy_cache[21] = (time.time(), [{'id': self.native}])
        self.expect_error('catalog_unavailable')

    def test_replaced_credential_revision_makes_warm_catalogue_cold(self):
        self.revision = 'replacement-envelope-fixture'
        self.expect_error('catalog_unavailable')
        self.assertEqual(pricing.member_catalog(self.member), {})
        self.assertEqual(pricing.compute_group_model_catalog(1), [])

    def test_confirmed_project_and_both_native_protocols(self):
        for protocol in ('openai', 'openai_responses'):
            with self.subTest(protocol=protocol):
                candidate, = self.select(protocol)
                self.assertEqual(candidate['upstream_model'], self.native)
                self.assertEqual(candidate['_official_revision'], self.revision)
                self.assertEqual(candidate['_official_market']['model_id'], self.native)
                self.assertEqual(candidate['_official_market']['source'], 'manual')

    def test_no_direct_gemini_claude_plain_or_compact(self):
        for name in ('gemini', 'claude', 'plain', 'openai_responses_compact'):
            with self.subTest(protocol=name):
                self.expect_error('unsupported_options', protocol=name)

    def test_missing_rate_does_not_use_public_alias_or_generic_fallback(self):
        self.rates.clear()
        self.rates[self.public] = self.row
        self.expect_error('pricing_unavailable')
        self.assertEqual(pricing.compute_group_model_catalog(1), [])
        items = route_modes.preview(1, {}, [], with_routes=True)
        self.assertTrue(all(not x['routes'] for x in items))

    def test_blank_model_is_not_an_unpriced_official_route(self):
        with self.assertRaises(router.GatewayError):
            router.select_candidates(1, model='', scope=('openai', False, '', False))

    def test_legacy_placeholder_pricing_row_is_not_a_concrete_official_tariff(self):
        self.row['source'] = 'fallback'
        self.expect_error('pricing_unavailable')

    def test_nonfinite_and_negative_rates_fail_closed(self):
        for invalid in (float('nan'), float('inf'), -0.1, None):
            with self.subTest(value=invalid):
                self.row['input_per_m'] = invalid
                self.expect_error('pricing_unavailable')

    def test_full_explicit_account_override_supports_unknown_native(self):
        self.rates.clear()
        self.accounts[21] = {'model_overrides': {self.public: {'cost_input_per_m': 5.0,
                                'cost_output_per_m': 9.0, 'cost_cache_read_per_m': 0.0}}}
        chosen, = self.select()
        self.assertEqual(chosen['_official_market']['source'], 'account_override')
        del self.accounts[21]['model_overrides'][self.public]['cost_cache_read_per_m']
        self.expect_error('pricing_unavailable')

    def test_wallet_key_permissions_and_group_prices_do_not_create_membership(self):
        self.unified['ghost'] = {'enabled': True}
        self.assertFalse(any(r['model_id']=='ghost' for r in pricing.compute_group_model_catalog(1)))
        self.assertFalse(any(r['model_id']=='ghost' for r in route_modes.preview(1, {'ghost':'speed'},
                                                                                  [], with_routes=True)))
        helper = dict(id=21, app='openai', name='unit')
        rows = [{25: 'irrelevant'}, {'id':'gpt-other'}, {'id':self.native}]
        aliases = model_registry.directory([helper], {21: rows}, {21:{self.public:self.native, 'ghost':'missing'}})
        self.assertEqual([r['model_id'] for r in aliases], [self.public])

    def test_disabled_provider_does_not_use_cache_or_mask_working_legacy(self):
        self.gate.return_value = False
        self.assertFalse(pricing.official_catalog_fresh(21))
        self.assertEqual(pricing.member_catalog(self.member), {})
        self.expect_error('provider_disabled')
        self.group['members'].append(self.legacy)
        self.assertEqual(self.select()[0]['app'], 'newapi')

    def test_unknown_official_does_not_displace_legacy_route(self):
        self.cache.clear()
        self.group['members'].append(self.legacy)
        selected, = self.select()
        self.assertEqual(selected['app'], 'newapi')
        self.assertNotIn('_official_market', selected)
        self.assertTrue(any(r['model_id'] == 'ghost' for r in route_modes.preview(1, {}, [], with_routes=False)))

    def test_unknown_official_does_not_affect_legacy_calculation(self):
        self.rates.clear()
        self.group['members'] = [self.legacy]
        self.assertEqual(self.select()[0]['app'], 'newapi')
        self.assertEqual(self.lookup.call_count, 0)

    def test_native_tariff_and_cache_not_double_counted_on_settlement(self):
        self.accounts[21] = {'sale_markup_pct': 0.0}
        rates = self.select()[0]['_official_market']
        self.accounts[21] = {'sale_markup_pct': 100}
        self.unified[self.public] = {'enabled': True, 'sale_input_per_m': 999,
                                     'sale_output_per_m': 999, 'sale_cache_read_per_m': 999,
                                     'sale_cache_write_per_m': 999}
        bill = pricing.calculate_request_billing(1,21,self.public,official_market=rates,
                    upstream_model=self.native,prompt_tokens=100,cache_read_tokens=40,completion_tokens=20)
        self.assertAlmostEqual(bill['upstream_cost_od'], 0.00048, places=8)
        self.assertAlmostEqual(bill['sale_cost_od'], 0.00048, places=8)
        self.assertEqual(bill['pricing_source'], 'optimal')
        self.assertEqual(bill['price_snapshot']['market']['source'], 'manual')


class OfficialRevisionFixture(unittest.TestCase):
    """Independent local cache states on one throwaway database, no processes or sockets."""
    first_key = "sk-proj-only-fake-first-key"
    second_key = "sk-proj-only-fake-second-key"

    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(db, DATA_DIR=scratch, DB_PATH=scratch / "fixture.db"))
        self.enterContext(patch.dict(os.environ, {"ODAI_OPENAI_KEY_ENABLED":"1",
            "ODAI_OPENAI_CREDENTIAL_KEY": Fernet.generate_key().decode("ascii")}))
        self.cache = {}
        self.enterContext(patch.multiple(chat, _models_cache={}, _models_generation={}, _official_models_cache=self.cache))
        db.init_db()
        self.account = db.create_account(db.OPENAI_APP, "Fictional project", {"api_key":self.first_key}, {})
        self.catalog = self.enterContext(patch.object(openai_provider, "list_models", side_effect=self.fake_models))

    def fake_models(self, credential):
        return [{"id": {self.first_key:"fixture-before", self.second_key:"fixture-after"}[credential["api_key"]]}]

    def rotate(self):
        # No chat.invalidate_models here: equivalent to rotation handled by a separate worker.
        db.update_account(self.account, credential={"api_key":self.second_key})

    def test_remote_rotation_rechecks_fresh_cache_without_local_notification(self):
        self.assertEqual(chat.fetch_models_for_account(self.account)[0]["id"], "fixture-before")
        revision, _ = chat.cached_official_catalog(self.account)
        self.assertEqual(revision, db.get_account_secret(self.account)["_official_revision"])
        db.update_account(self.account, name="Only metadata")
        self.assertEqual(chat.fetch_models_for_account(self.account)[0]["id"], "fixture-before")
        self.assertEqual(self.catalog.call_count, 1)
        self.rotate()
        self.assertIsNone(chat.cached_official_catalog(self.account))
        self.assertFalse(pricing.official_catalog_fresh(self.account))
        self.assertEqual(chat.fetch_models_for_account(self.account)[0]["id"], "fixture-after")
        self.assertEqual(self.catalog.call_count, 2)
        after, _ = chat.cached_official_catalog(self.account)
        self.assertNotEqual(after, revision)
        for sensitive in (self.first_key, self.second_key, "official_key_v1"):
            self.assertNotIn(sensitive, repr(self.cache))
        self.assertNotIn(after, repr(db.get_account(self.account)))
        db.delete_account(self.account)
        self.assertIsNone(chat.cached_official_catalog(self.account))

    def test_late_old_result_is_never_published_and_cannot_evict_newer_catalogue(self):
        def delayed_mock(credential):
            self.assertEqual(credential["api_key"], self.first_key)
            self.rotate()
            # A second fetch completes first on this worker, using the now-current credential.
            self.catalog.side_effect = self.fake_models
            self.assertEqual(chat.fetch_models_for_account(self.account)[0]["id"], "fixture-after")
            return self.fake_models(credential)
        self.catalog.side_effect = delayed_mock
        with self.assertRaises(chat.ChatError) as caught:
            chat.fetch_models_for_account(self.account)
        self.assertEqual(caught.exception.details["code"], "catalog_unavailable")
        self.assertEqual(chat.cached_official_catalog(self.account)[1][0]["id"], "fixture-after")

    def test_remote_rotation_preserves_empty_list_once_confirmed_for_new_project(self):
        chat.fetch_models_for_account(self.account)
        self.rotate()
        self.catalog.side_effect = None
        self.catalog.return_value = []
        self.assertEqual(chat.fetch_models_for_account(self.account), [])
        self.assertTrue(pricing.official_catalog_fresh(self.account))
        self.assertEqual(chat.fetch_models_for_account(self.account), [])
        self.assertEqual(self.catalog.call_count, 2)

    def test_same_key_saved_again_has_distinct_ciphertext_revision(self):
        chat.fetch_models_for_account(self.account)
        before, _ = chat.cached_official_catalog(self.account)
        db.update_account(self.account, credential={"api_key":self.first_key})
        self.assertNotEqual(before, db.official_credential_revision(self.account))
        self.assertIsNone(chat.cached_official_catalog(self.account))

    def test_bootstrap_disabled_does_not_use_verified_cache_or_call_provider(self):
        chat.fetch_models_for_account(self.account)
        with patch.dict(os.environ, {"ODAI_OPENAI_KEY_ENABLED":"0"}):
            self.assertIsNone(chat.cached_official_catalog(self.account))
            with self.assertRaises(chat.ChatError):
                chat.fetch_models_for_account(self.account)
        self.assertEqual(self.catalog.call_count, 1)

    def test_gateway_does_not_dispatch_old_catalogue_on_replacement_key(self):
        import asyncio

        chat.fetch_models_for_account(self.account)
        rev = db.official_credential_revision(self.account)
        self.rotate()
        member = dict(account_id=self.account, app=db.OPENAI_APP, _official_revision=rev)
        for streaming, execute in [(False, gateway_api._execute_nonstream), (True, gateway_api._execute_stream)]:
            with self.subTest(streaming=streaming), patch.object(
                gateway_api, "_candidates", return_value=[member]
            ), patch.object(gateway_api, "_reserve") as reserve, patch.object(
                openai_provider, "complete", side_effect=AssertionError("unexpected generation")
            ) as complete, patch.object(
                gateway_api, "_stream_official", side_effect=AssertionError("unexpected streaming")
            ) as stream, patch.object(gateway_db, "record_usage") as capture:
                req = gateway_protocols.CanonicalRequest("openai", "fixture-before", [], stream=streaming)
                key = dict(id=1, user_id=1, group_id=1, _route={"steps":[]})
                response = asyncio.run(execute(req, key, ""))
                self.assertEqual(response.status_code, 503)
                self.assertEqual(json.loads(response.body)["error"]["code"], "catalog_unavailable")
                reserve.assert_not_called()
                complete.assert_not_called()
                stream.assert_not_called()
                logged = repr(capture.call_args)
                for sensitive in (rev, self.first_key, self.second_key, "_official_revision"):
                    self.assertNotIn(sensitive, logged)
                    self.assertNotIn(sensitive.encode(), response.body)
