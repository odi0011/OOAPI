import pathlib
import time
import unittest
from unittest.mock import patch

from app import chat, gateway_api as api, gateway_router as router, model_registry as registry


def catalog():
    return chat._wb_limits(dict(
        maxOutputTokens=128000, supportsToolCall=True, supportsReasoning=True,
        reasoning=dict(supportedEfforts=["low","high","max"],defaultEffort="high",canDisableThinking=True)))


class Contract(unittest.TestCase):
    def test_effort_controls(self):
        cases = [
            ({}, {}),
            ({"reasoning":{"effort":"low","summary":"auto"}}, {"reasoning_effort":"low"}),
            ({"thinking":{"type":"adaptive"},"output_config":{"effort":"high"}}, {"reasoning_effort":"high"}),
            ({"thinking":{"type":"enabled"}}, {"reasoning_effort":"high"}),
            ({"reasoning_effort":"max"}, {"reasoning_effort":"max"}),
            ({"reasoning_effort":"none"}, {"thinking":{"type":"disabled"}}),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                extra = registry.reasoning_options("deepseek-flash",body)
                self.assertEqual(chat.wb_options(extra,catalog(),api._effort(body)),expected)

    def test_different_native_model(self):
        raw = chat._wb_limits(dict(reasoning=dict(supportedEfforts=["high","xhigh"],canDisableThinking=False)))
        self.assertEqual(chat.wb_options({"reasoning_effort":"high"},raw,"xhigh"),{"reasoning_effort":"xhigh"})
        with self.assertRaises(ValueError):
            chat.wb_options({"reasoning_effort":"low"},raw,"low")
        with self.assertRaises(ValueError):
            chat.wb_options({"thinking":{"type":"disabled"}},raw)
        self.assertEqual(chat.wb_options({},raw),{})

    def test_unknown_catalog(self):
        opts = {"thinking":{"type":"enabled"},"parallel_tool_calls":False}
        self.assertEqual(chat.wb_options(opts,{}),opts)
        self.assertEqual(chat._wb_limits({"reasoning":{"effort":"high"}})["wb_reasoning"],{})

    def test_bound_account(self):
        aid=42
        model="deepseek-v4.1-flash"
        m=dict(account_id=aid,app="workbuddy",model_routes={"deepseek-flash":model},enabled=True,priority=1,weight=1)
        self.enterContext(patch.object(chat,"_models_cache",{aid:(time.time(),[dict(catalog(),id=model)])}))
        self.enterContext(patch.object(router.gateway_db,"get_group",return_value=dict(
            strategy="priority",enabled=True,members=[m])))
        self.enterContext(patch.object(router.db,"load_settings",return_value={}))
        req=api.proto.CanonicalRequest("claude","deepseek-flash",[dict(role="user",content="private")],
            extra={"thinking":{"type":"enabled"},"reasoning_effort":"high"},max_tokens=32000)
        def route(limit):
            return router.select_candidates(1,model=req.model,options=req.extra,scope=api._scope(req),
                requested_effort="high",output_limit=limit)[0]
        native=api._upstream_request(req,route(req.max_tokens))
        self.assertEqual(native.extra,{"reasoning_effort":"high"})
        self.assertIn("thinking",req.extra)
        self.assertEqual(native.model,model)
        self.assertNotIn("private",str(api._attempt(aid,native,"workbuddy")))
        with self.assertRaises(router.GatewayError):
            route(128001)

    def test_policy_retains_only_valid_request_id(self):
        for rid,expected in [("a"*32,"a"*32),("unsafe text",None)]:
            with self.assertRaises(chat.ChatError) as error:
                chat._check_upstream_policy({"requestId":rid,"error":{"code":11128}})
            self.assertEqual(error.exception.details["request_id"],expected)
            self.assertTrue(error.exception.details["terminal"])
            self.assertNotIn(rid,error.exception.message)


class PolicyTrace(unittest.IsolatedAsyncioTestCase):
    async def test_policy_and_trace(self):
        rid = "b"*32

        def reject(*args,**kwargs):
            chat._check_upstream_policy(dict(code=11128,requestId=rid))
        req=api.proto.CanonicalRequest("openai","m",[])
        with patch.object(chat,"chat_stream_for_account_messages",reject):
            with self.assertRaises(router.GatewayError) as error:
                await anext(api._stream_ide_bridge(1,req))
        self.assertEqual(error.exception.code,"policy_denied")
        self.assertTrue(api._terminal(error.exception))
        self.assertIn(rid,api._rejection_step(1,error.exception)["reason"])
        self.assertNotIn(rid,error.exception.message)


class SmartAdaptThinkingContract(unittest.TestCase):
    def _setup_group(self, members, cache):
        self.enterContext(patch.object(chat, "_models_cache", cache))
        self.enterContext(patch.object(router.gateway_db, "get_group", return_value=dict(
            strategy="priority", enabled=True, members=members,
        )))
        self.enterContext(patch.object(router.db, "load_settings", return_value={}))

    def test_smart_adapt_keeps_alive_when_model_forbids_disabling_thinking(self):
        aid = 17
        model = "hy4.1-flash"
        meta = dict(
            chat._wb_limits(dict(
                maxOutputTokens=32000,
                supportsToolCall=True,
                supportsReasoning=True,
                reasoning=dict(supportedEfforts=["low", "high"], defaultEffort="high", canDisableThinking=False),
            )),
            id=model,
        )
        m = dict(account_id=aid, app="codebuddy_ai", model_routes={model: model}, enabled=True, priority=1, weight=1)
        self._setup_group([m], {aid: (time.time(), [meta])})
        req = api.proto.CanonicalRequest(
            "claude", model, [dict(role="user", content="hi")],
            extra={"thinking": {"type": "disabled"}},
            max_tokens=1024,
        )
        # Strict mode (smart_adapt=False) still rejects
        with self.assertRaises(router.GatewayError) as err:
            router.select_candidates(
                1, model=req.model, options=req.extra, scope=api._scope(req),
                requested_effort="", output_limit=req.max_tokens, smart_adapt=False,
            )
        self.assertEqual(err.exception.status_code, 400)
        self.assertIn("不允许关闭思考", err.exception.message)

        # Smart adapt mode falls back to model default and keeps request alive
        cand = router.select_candidates(
            1, model=req.model, options=req.extra, scope=api._scope(req),
            requested_effort="", output_limit=req.max_tokens, smart_adapt=True,
        )[0]
        self.assertEqual(cand["_effort_plan"], {"requested": "disabled", "effective": "high"})
        native = api._upstream_request(req, cand)
        self.assertEqual(native.extra, {"reasoning_effort": "high"})
        self.assertNotIn("thinking", native.extra)

    def test_smart_adapt_no_default_effort_leaves_empty_default(self):
        raw = chat._wb_limits(dict(reasoning=dict(supportedEfforts=["high", "xhigh"], canDisableThinking=False)))
        self.assertEqual(chat.wb_options({"thinking": {"type": "disabled"}}, raw, smart_adapt=True), {})

    def test_smart_adapt_prefers_exact_can_disable_candidate_before_adapting(self):
        model = "hy4.1-flash"
        locked = dict(
            chat._wb_limits(dict(reasoning=dict(supportedEfforts=["high"], defaultEffort="high", canDisableThinking=False))),
            id=model,
        )
        flexible = dict(
            chat._wb_limits(dict(reasoning=dict(supportedEfforts=["high"], defaultEffort="high", canDisableThinking=True))),
            id=model,
        )
        m1 = dict(account_id=101, app="codebuddy_ai", model_routes={model: model}, enabled=True, priority=10, weight=1)
        m2 = dict(account_id=102, app="workbuddy_ai", model_routes={model: model}, enabled=True, priority=1, weight=1)
        self._setup_group([m1, m2], {101: (time.time(), [locked]), 102: (time.time(), [flexible])})
        req = api.proto.CanonicalRequest("claude", model, [dict(role="user", content="hi")], extra={"thinking": {"type": "disabled"}})
        cands = router.select_candidates(
            1, model=req.model, options=req.extra, scope=api._scope(req),
            requested_effort="", smart_adapt=True,
        )
        self.assertEqual([c["account_id"] for c in cands], [102])
        self.assertEqual(cands[0]["_wb_options"], {"thinking": {"type": "disabled"}})

    def test_smart_adapt_strips_reasoning_when_model_does_not_support_reasoning(self):
        aid = 19
        model = "plain-chat"
        meta = dict(chat._wb_limits(dict(supportsReasoning=False)), id=model)
        m = dict(account_id=aid, app="workbuddy_ai", model_routes={model: model}, enabled=True, priority=1, weight=1)
        self._setup_group([m], {aid: (time.time(), [meta])})
        req = api.proto.CanonicalRequest(
            "claude", model, [dict(role="user", content="hi")],
            extra={"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
        )
        with self.assertRaises(router.GatewayError):
            router.select_candidates(
                1, model=model, options=req.extra, scope=api._scope(req),
                requested_effort="high", smart_adapt=False,
            )
        cand = router.select_candidates(
            1, model=model, options=req.extra, scope=api._scope(req),
            requested_effort="high", smart_adapt=True,
        )[0]
        self.assertEqual(cand["_effort_plan"], {"requested": "high", "effective": "disabled"})
        self.assertEqual(api._upstream_request(req, cand).extra, {})

    def test_reasoning_options_and_router_smart_adapt_for_registry_locked_models(self):
        # Strict mode rejects disabling thinking on glm-5.3
        with self.assertRaises(ValueError):
            registry.reasoning_options("glm-5.3", {"thinking": {"type": "disabled"}}, smart_adapt=False)
        # Smart adapt defers to router rather than raising early
        opts = registry.reasoning_options("glm-5.3", {"thinking": {"type": "disabled"}}, smart_adapt=True)
        self.assertEqual(opts, {"thinking": {"type": "disabled"}})
        # And router adapts for uncached relay / catalog members using registry capability
        m = dict(account_id=201, app="newapi", model_routes={}, enabled=True, priority=1, weight=1)
        self._setup_group([m], {})
        req = api.proto.CanonicalRequest("claude", "glm-5.3", [dict(role="user", content="hi")], extra=opts)
        cand = router.select_candidates(
            1, model="glm-5.3", options=req.extra, scope=api._scope(req),
            requested_effort="", smart_adapt=True,
        )[0]
        self.assertEqual(cand["_effort_plan"], {"requested": "disabled", "effective": "max"})
        self.assertEqual(cand["_effort_options"], {"reasoning_effort": "max"})


class UsageLogSmartAdaptTagTest(unittest.TestCase):
    def test_list_usage_logs_exposes_key_smart_adapt_archive_and_legacy_fallback(self):
        import json, tempfile
        from app import auth, db, gateway_db

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(db, "DB_PATH", pathlib.Path(tmp) / "panel.db"):
                db.init_db()
                user = auth.register_user("adapt_user", "Secret12345!")
                gid = gateway_db.create_group({"name": "g1", "members": []})["id"]
                k_on, _ = gateway_db.create_gateway_key(user["id"], {"group_id": gid, "name": "on-key", "smart_adapt": True})
                k_off, _ = gateway_db.create_gateway_key(user["id"], {"group_id": gid, "name": "off-key", "smart_adapt": False})

                id_on = gateway_db.record_usage(
                    key_id=k_on["id"], user_id=user["id"], group_id=gid, account_id=None,
                    protocol="claude", model="hy4.1-flash", prompt_tokens=1, completion_tokens=1,
                )
                id_off = gateway_db.record_usage(
                    key_id=k_off["id"], user_id=user["id"], group_id=gid, account_id=None,
                    protocol="claude", model="hy4.1-flash", prompt_tokens=1, completion_tokens=1,
                )
                # Toggle k_on off after logging: archived snapshot must remain True
                gateway_db.update_gateway_key(k_on["id"], {"smart_adapt": False}, user_id=user["id"])

                # Simulate a legacy log without key_smart_adapt in archive_json
                id_legacy = gateway_db.record_usage(
                    key_id=k_off["id"], user_id=user["id"], group_id=gid, account_id=None,
                    protocol="claude", model="hy4.1-flash", prompt_tokens=1, completion_tokens=1,
                )
                gateway_db.update_gateway_key(k_off["id"], {"smart_adapt": True}, user_id=user["id"])
                with db.db() as conn:
                    raw = conn.execute("SELECT archive_json FROM gateway_usage_logs WHERE id=?", (id_legacy,)).fetchone()[0]
                    arch = json.loads(raw or "{}")
                    arch.pop("key_smart_adapt", None)
                    conn.execute("UPDATE gateway_usage_logs SET archive_json=? WHERE id=?", (json.dumps(arch), id_legacy))

                for is_admin in (True, False):
                    by_id = {
                        row["id"]: row
                        for row in gateway_db.list_usage_logs(user_id=user["id"], is_superadmin=is_admin)
                    }
                    self.assertIs(by_id[id_on]["key_smart_adapt"], True)
                    self.assertIs(by_id[id_off]["key_smart_adapt"], False)
                    # Legacy log falls back to live key smart_adapt (now True)
                    self.assertIs(by_id[id_legacy]["key_smart_adapt"], True)
