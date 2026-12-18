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
        self.enterContext(patch("app.platform_db.list_group_unified_prices",return_value={}))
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
