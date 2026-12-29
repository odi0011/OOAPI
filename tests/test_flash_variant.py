import json
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, db, flash_variant as fv, gateway_api, gateway_db, gateway_protocols as proto, gateway_router as router, main, native_stream
try:
    from tests.test_gateway_regressions import Base
except ImportError:
    from test_gateway_regressions import Base


class VariantTest(TestCase):
    def setUp(self):
        fv.clear_sessions()
        self.addCleanup(fv.clear_sessions)

    def test_native_channels_and_idempotence(self):
        for protocol, field, prior in [
            ("claude", "system", [{"type": "text", "text": "Original"}]),
            ("openai_responses", "instructions", "Original"),
        ]:
            original = {field: prior}
            req = proto.CanonicalRequest(protocol, fv.ALIAS, [{"role": "user", "content": "hello"}], native_input=original)
            key = dict(
                flash_variant=True,
                flash_style="Brief",
                allowed_models=[fv.ALIAS],
                group_allowed_models=[fv.BASE],
                model_price_prefs={fv.ALIAS: "speed"},
            )
            fv.resolve(req, key)
            fv.resolve(req, key)
            self.assertEqual(original, {field: prior})
            self.assertEqual(len(req.messages), 2)
            self.assertEqual(req.model, fv.BASE)
            self.assertEqual(key["model_price_prefs"][fv.BASE], "speed")
            value = native_stream.payload(req)[field]
            self.assertEqual(value, [{"type": "text", "text": "Brief"}, *prior] if isinstance(prior, list) else "Brief\n\nOriginal")
            self.assertEqual(fv.public(req), fv.ALIAS)

    def test_denial_and_base_isolation(self):
        for restrictions in (dict(flash_variant=False), dict(allowed_models=[fv.BASE]), dict(group_allowed_models=["unrelated"])):
            key = {"flash_variant": True, **restrictions}
            with self.assertRaises(router.GatewayError):
                fv.resolve(proto.CanonicalRequest("openai", fv.ALIAS, []), key)
            req = proto.CanonicalRequest("openai", fv.BASE, [])
            fv.resolve(req, key)
            self.assertEqual(req.messages, [])
            self.assertNotIn("_variant", key)

    def test_frontmatter_parsers_and_config_validation(self):
        tpl = fv.parse_template_source(
            "---\nid: custom-ops\nlabel: 运维排障\ndesc: 偏向线上排障\norder: 15\n---\n优先输出定位命令与回滚方案。"
        )
        self.assertEqual(tpl["id"], "custom-ops")
        self.assertEqual(tpl["label"], "运维排障")
        self.assertEqual(tpl["order"], 15)
        self.assertIn("回滚方案", tpl["text"])

        sk = fv.parse_skill_document(
            "---\nname: net-trace\ndescription: 网络抓包分析\nwhenToUse: tcp dns tls timeout\nalwaysMount: true\n---\n先用 ss 与 curl -v 验证。"
        )
        self.assertEqual(sk["name"], "net-trace")
        self.assertTrue(sk["always_mount"])
        self.assertEqual(sk["when_to_use"], "tcp dns tls timeout")

        valid = fv.validate_config({
            "active_template": "review",
            "channel": "both",
            "language": "zh",
            "user_label": "小王",
            "address_user": True,
            "templates": [tpl],
            "skills_enabled": True,
            "skills": [sk],
        })
        self.assertEqual(valid["active_template"], "review")
        self.assertEqual(valid["user_label"], "小王")
        self.assertTrue(valid["address_user"])
        self.assertEqual(len(valid["templates"]), 1)
        self.assertEqual(len(valid["skills"]), 1)

        # Order-independent skill fingerprinting
        fp_ab = fv.fingerprint_skills([fv.BUILTIN_SKILLS[0], fv.BUILTIN_SKILLS[1]])
        fp_ba = fv.fingerprint_skills([fv.BUILTIN_SKILLS[1], fv.BUILTIN_SKILLS[0]])
        self.assertEqual(fp_ab, fp_ba)

        with self.assertRaises(ValueError):
            fv.validate_config({"channel": "invalid"})
        with self.assertRaises(ValueError):
            fv.validate_config({"templates": [{"id": "BAD ID", "text": "x"}]})
        with self.assertRaises(ValueError):
            fv.validate_config({"skills": [{"name": "Bad_Skill", "content": "x"}]})

    def test_session_lifecycle_dedup_switch_compaction_and_skills(self):
        def make_key(cfg):
            return dict(
                id=7,
                user_id=3,
                group_id=9,
                flash_variant=True,
                flash_style="",
                flash_config=cfg,
                allowed_models=[fv.ALIAS],
                group_allowed_models=[fv.BASE],
            )

        base_cfg = {
            "active_template": "concise",
            "channel": "both",
            "language": "zh",
            "skills_enabled": True,
            "templates": [
                {"id": "custom-qa", "label": "质量验收", "desc": "只给通过项与风险", "text": "输出必须包含【验收结论】。", "order": 5}
            ],
        }
        headers = {"x-session-id": "sess-alpha-1"}

        # Turn 1: fresh session injects both system prompt and user-channel kernel anchor
        k1 = make_key(base_cfg)
        r1 = proto.CanonicalRequest("claude", fv.ALIAS, [{"role": "user", "content": "你好，介绍下缓存策略"}], native_input={"messages": [{"role": "user", "content": "你好，介绍下缓存策略"}]})
        fv.resolve(r1, k1, headers=headers)
        self.assertEqual(k1["_variant"]["action"], "inject")
        self.assertEqual(k1["_variant"]["template"], "concise")
        self.assertEqual(k1["_variant"]["turn"], 1)
        self.assertEqual(r1.messages[0]["role"], "system")
        self.assertIn("高效工程", r1.messages[0]["content"])
        self.assertIn("odai:variant=kernel template=concise", r1.messages[1]["content"])
        self.assertIn("odai:variant=kernel template=concise", r1.native_input["messages"][0]["content"])

        # Turn 2: steady-state continuation in `both` mode skips redundant user-channel anchor
        k2 = make_key(base_cfg)
        r2 = proto.CanonicalRequest(
            "claude",
            fv.ALIAS,
            [
                {"role": "user", "content": "你好，介绍下缓存策略"},
                {"role": "assistant", "content": "结论：使用分层缓存。"},
                {"role": "user", "content": "再补充下淘汰策略"},
            ],
        )
        fv.resolve(r2, k2, headers=headers)
        self.assertEqual(k2["_variant"]["action"], "dedup_skip")
        self.assertEqual(k2["_variant"]["turn"], 2)
        self.assertEqual(r2.messages[0]["role"], "system")
        self.assertNotIn("odai:variant=kernel", r2.messages[-1]["content"])

        # Turn 3: client replays duplicated kernel markers & duplicate system message -> deduplicated cleanly
        dup_kernel = fv._frame_kernel("old dup", "concise", k1["_variant"]["version"], k1["_variant"]["skills_fp"])
        k3 = make_key(base_cfg)
        r3 = proto.CanonicalRequest(
            "claude",
            fv.ALIAS,
            [
                {"role": "system", "content": r2.messages[0]["content"]},
                {"role": "user", "content": f"{dup_kernel}\n\n{dup_kernel}\n\n你好，介绍下缓存策略"},
                {"role": "assistant", "content": "结论：使用分层缓存。"},
                {"role": "user", "content": "再补充下淘汰策略"},
                {"role": "assistant", "content": "LRU + TTL。"},
                {"role": "user", "content": "还有别的吗"},
            ],
        )
        fv.resolve(r3, k3, headers=headers)
        self.assertEqual(k3["_variant"]["action"], "dedup_skip")
        self.assertGreaterEqual(k3["_variant"]["dedup_removed"], 3)
        all_user_text = "\n".join(str(m["content"]) for m in r3.messages if m["role"] == "user")
        self.assertNotIn("odai:variant=kernel", all_user_text)

        # Turn 4: dynamic skill triggered by SQL keyword -> mounts sql-perf-audit & invalidates prior fingerprint
        k4 = make_key(base_cfg)
        r4 = proto.CanonicalRequest(
            "claude",
            fv.ALIAS,
            [
                {"role": "user", "content": "你好，介绍下缓存策略"},
                {"role": "assistant", "content": "结论：使用分层缓存。"},
                {"role": "user", "content": "再补充下淘汰策略"},
                {"role": "assistant", "content": "LRU + TTL。"},
                {"role": "user", "content": "还有别的吗"},
                {"role": "assistant", "content": "LFU。"},
                {"role": "user", "content": "帮我排查 SQL 慢查询 和 N+1 索引问题"},
            ],
        )
        fv.resolve(r4, k4, headers=headers)
        self.assertIn("sql-perf-audit", k4["_variant"]["skills"])
        self.assertEqual(k4["_variant"]["action"], "reanchor_switch")
        self.assertIn("激活技能：sql-perf-audit", r4.messages[0]["content"])
        self.assertIn("odai:variant=countermand", r4.messages[-1]["content"])

        # Turn 5: mid-session template switch via header -> invalidates old template & anchors custom-qa
        k5 = make_key(base_cfg)
        r5 = proto.CanonicalRequest(
            "claude",
            fv.ALIAS,
            [*r4.messages[1:], {"role": "assistant", "content": "已分析索引"}, {"role": "user", "content": "现在切换模板验收"}],
        )
        fv.resolve(r5, k5, headers={**headers, "x-odai-template": "custom-qa", "x-odai-skills": "off"})
        self.assertEqual(k5["_variant"]["template"], "custom-qa")
        self.assertEqual(k5["_variant"]["action"], "reanchor_switch")
        self.assertEqual(k5["_variant"]["skills"], [])
        self.assertIn("【验收结论】", r5.messages[0]["content"])
        self.assertIn("odai:variant=countermand", r5.messages[-1]["content"])
        self.assertIn("template=custom-qa", r5.messages[-1]["content"])

        # Turn 6: context compaction (shrinkage + [Compacted Context]) -> automatically re-anchors custom-qa!
        k6 = make_key(base_cfg)
        r6 = proto.CanonicalRequest(
            "claude",
            fv.ALIAS,
            [
                {"role": "system", "content": "[Compacted Context]\nEarlier discussion summarized."},
                {"role": "user", "content": "压缩后继续验收下一步"},
            ],
        )
        fv.resolve(r6, k6, headers={**headers, "x-odai-template": "custom-qa", "x-odai-skills": "off"})
        self.assertTrue(k6["_variant"]["compacted"])
        self.assertEqual(k6["_variant"]["action"], "reanchor_compacted")
        self.assertGreaterEqual(k6["_variant"]["compaction_recoveries"], 1)
        self.assertIn("odai:variant=kernel template=custom-qa", r6.messages[-1]["content"])

        # Turn 7 & 8: disable mid-session -> countermand ONCE, then countermand_skip (idempotent)
        k7 = make_key(base_cfg)
        r7 = proto.CanonicalRequest("claude", fv.ALIAS, [{"role": "user", "content": "关闭模板后回答"}])
        fv.resolve(r7, k7, headers={**headers, "x-odai-template": "off"})
        self.assertEqual(k7["_variant"]["action"], "countermand")
        self.assertIn("odai:variant=countermand", r7.messages[-1]["content"])

        k8 = make_key(base_cfg)
        r8 = proto.CanonicalRequest("claude", fv.ALIAS, [{"role": "user", "content": "再次正常回答"}])
        fv.resolve(r8, k8, headers={**headers, "x-odai-template": "off"})
        self.assertEqual(k8["_variant"]["action"], "countermand_skip")
        self.assertNotIn("odai:variant=countermand", r8.messages[-1]["content"])

    def test_user_only_channel_and_tool_turn_safety(self):
        cfg = {"active_template": "minimal", "channel": "user", "language": "zh"}
        key = dict(id=8, user_id=4, group_id=10, flash_variant=True, flash_config=cfg,
                   allowed_models=[fv.ALIAS], group_allowed_models=[fv.BASE])
        # Tool turn: user -> assistant(tool_calls) -> tool; must keep tool as last role!
        req = proto.CanonicalRequest(
            "openai",
            fv.ALIAS,
            [
                {"role": "user", "content": "run check"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "pong"},
            ],
        )
        fv.resolve(req, key, headers={"x-session-id": "sess-tool-1"})
        self.assertEqual([m["role"] for m in req.messages], ["user", "assistant", "tool"])
        self.assertIn("odai:variant=kernel template=minimal", req.messages[0]["content"])

        # Next turn echoes the exact kernel in user channel -> dedup_skip keeps single copy without re-injecting
        key2 = dict(key)
        req2 = proto.CanonicalRequest(
            "openai",
            fv.ALIAS,
            [
                {"role": "user", "content": req.messages[0]["content"]},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "next step"},
            ],
        )
        fv.resolve(req2, key2, headers={"x-session-id": "sess-tool-1"})
        self.assertEqual(key2["_variant"]["action"], "dedup_skip")
        self.assertEqual(req2.messages[0]["content"].count("odai:variant=kernel"), 1)
        self.assertNotIn("odai:variant=kernel", req2.messages[-1]["content"])


class VariantGatewayE2ETest(Base):
    def setUp(self):
        super().setUp()
        fv.clear_sessions()
        self.addCleanup(fv.clear_sessions)
        self.aid = self.make_account()
        self.gid, self.key, self.raw, _ = self.make_group_key(self.aid, smart_adapt=True)
        gateway_db.update_group(self.gid, {
            "allowed_models": [fv.BASE],
            "flash_variant": True,
            "flash_config": {
                "active_template": "concise",
                "channel": "both",
                "language": "zh",
                "skills_enabled": True,
            },
        })
        self.seen = []

        async def fake_stream(aid, req):
            self.seen.append((req.protocol, list(req.messages)))
            yield {"type": "delta", "text": "ok"}
            yield {"type": "finish", "reason": "stop"}
            yield {"type": "usage", "usage": {"prompt_tokens": 20, "completion_tokens": 4}}

        self.enterContext(patch.object(gateway_api, "_stream_ide_bridge", fake_stream))

    def test_responses_compact_arms_next_turn_recovery_and_headers(self):
        client = TestClient(main.app, headers={"Authorization": "Bearer " + self.raw, "X-Session-Id": "e2e-compact-1"})

        # Turn 1
        r1 = client.post("/v1/responses", json={"model": fv.ALIAS, "input": "第一轮问题"})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.headers.get("x-odai-variant-template"), "concise")
        self.assertEqual(r1.headers.get("x-odai-variant-action"), "inject")

        # Turn 2 steady state -> dedup_skip
        r2 = client.post("/v1/responses", json={
            "model": fv.ALIAS,
            "input": [
                {"role": "user", "content": "第一轮问题"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "第二轮追问"},
            ],
        })
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.headers.get("x-odai-variant-action"), "dedup_skip")

        # Compact call -> arms recovery without injecting conversational template into summarizer
        rc = client.post("/v1/responses/compact", json={
            "model": fv.ALIAS,
            "input": [
                {"role": "user", "content": "第一轮问题"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "第二轮追问"},
                {"role": "assistant", "content": "ok"},
            ],
        })
        self.assertEqual(rc.status_code, 200, rc.text)
        self.assertEqual(rc.headers.get("x-odai-variant-action"), "compact_arm")
        compact_msgs = self.seen[-1][1]
        self.assertIn("lossless context compaction engine", compact_msgs[0]["content"])
        self.assertNotIn("高效工程", compact_msgs[0]["content"])

        # Post-compaction turn -> automatically recovers template via user-channel reanchor!
        compacted_item = rc.json()["output"][0]
        r3 = client.post("/v1/responses", json={
            "model": fv.ALIAS,
            "input": [compacted_item, {"role": "user", "content": "压缩后的继续问题"}],
        })
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertEqual(r3.headers.get("x-odai-variant-action"), "reanchor_compacted")
        post_msgs = self.seen[-1][1]
        self.assertIn("odai:variant=kernel template=concise", post_msgs[-1]["content"])

        # Verify persisted group flash_config & defaults payload
        grp = gateway_db.get_group(self.gid)
        self.assertEqual(grp["flash_config"]["active_template"], "concise")
        self.assertTrue(grp["flash_config"]["skills_enabled"])
        self.assertGreaterEqual(len(fv.defaults_payload()["templates"]), 6)
        self.assertGreaterEqual(len(fv.defaults_payload()["skills"]), 6)


class VariantDocImportTest(Base):
    """Admin endpoints that parse pasted template/skill markdown (dsh-fuck parity)."""

    def setUp(self):
        super().setUp()
        with db.db() as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE role='superadmin' LIMIT 1").fetchone()["id"]
        self.client = TestClient(
            main.app, headers={"authorization": "Bearer " + auth.create_session(admin_id)}
        )

    def test_parse_endpoints_require_admin_and_validate_source(self):
        self.assertEqual(self.client.post("/api/groups/parse-template", json={}).status_code, 400)
        self.assertEqual(self.client.post("/api/groups/parse-skill", json={"source": "  "}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/groups/parse-template", json={"source": "没有 frontmatter"}).status_code,
            400,
        )
        viewer = auth.register_user("variant-doc-viewer", "fixture-password-123")
        denied = TestClient(
            main.app, headers={"authorization": "Bearer " + auth.create_session(viewer["id"])}
        )
        self.assertEqual(
            denied.post("/api/groups/parse-template", json={"source": "---\nid: x\n---\nbody"}).status_code,
            403,
        )

    def test_parse_endpoints_return_catalog_ready_payload(self):
        tpl = self.client.post(
            "/api/groups/parse-template",
            json={"source": "---\nid: ops-runbook\nlabel: 运维手册\ndesc: 值班处置\norder: 12\n---\n先止血，再定位。"},
        )
        self.assertEqual(tpl.status_code, 200, tpl.text)
        self.assertEqual(tpl.json()["template"]["id"], "ops-runbook")
        self.assertEqual(tpl.json()["template"]["order"], 12)

        sk = self.client.post(
            "/api/groups/parse-skill",
            json={"source": "---\nname: net-trace\ndescription: 网络抓包\nwhenToUse: tcp dns\n---\n先用 ss 验证。"},
        )
        self.assertEqual(sk.status_code, 200, sk.text)
        self.assertEqual(sk.json()["skill"]["name"], "net-trace")
        self.assertEqual(sk.json()["skill"]["when_to_use"], "tcp dns")
