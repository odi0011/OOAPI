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


class VariantPromptPackTest(TestCase):
    """Built-in dsh-fuck break-armor sets, third-party sets and rev-* skill pack."""

    def setUp(self):
        fv.clear_sessions()
        self.addCleanup(fv.clear_sessions)

    def test_builtin_pack_catalog_complete_and_untruncated(self):
        payload = fv.defaults_payload()
        templates = {t["id"]: t for t in payload["templates"]}
        for tid in ("card", "lite", "deck", "wall", "infinite"):
            self.assertIn(tid, templates)
            self.assertTrue(templates[tid]["builtin"])
            self.assertEqual(templates[tid]["category"], "break_armor")
        for tid in ("author-coldbrew", "author-fujiang", "author-gen5", "author-helmd", "author-infinite"):
            self.assertIn(tid, templates)
            self.assertTrue(templates[tid]["builtin"])
            self.assertEqual(templates[tid]["category"], "third_party")
        self.assertEqual(templates["card"]["label"], "契约卡")
        self.assertGreater(len(templates["author-infinite"]["text"]), 100000)
        self.assertGreater(len(templates["author-fujiang"]["text"]), 10000)
        self.assertIn("RULES CARD", templates["card"]["text"])

        # Long prompt documents are valid in group config (old 16k cap lifted).
        cfg = fv.validate_config({"templates": [{"id": "big-doc", "label": "长文", "text": "规则" * 40000}]})
        self.assertEqual(len(cfg["templates"]), 1)
        self.assertEqual(cfg["templates"][0]["category"], "custom")

        skills = {s["name"]: s for s in payload["skills"]}
        rev_names = (
            "rev-workflow", "rev-pe-recon", "rev-ida", "rev-x64dbg", "rev-ghidra",
            "rev-unpack", "rev-dotnet-unity", "rev-patch", "rev-malware",
        )
        for name in rev_names:
            self.assertIn(name, skills)
            self.assertEqual(skills[name]["category"], "reverse")
            self.assertGreater(len(skills[name]["content"]), 1000)
            self.assertTrue(skills[name]["when_to_use"])
        for name in ("rev-recon", "rev-pe", "rev-android", "rev-proto", "rev-report"):
            self.assertEqual(skills[name]["category"], "reverse")

        packs = {p["id"]: p for p in payload["packs"]}
        self.assertEqual(
            packs["dsh-fuck-break-armor"]["template_ids"],
            ["card", "lite", "deck", "wall", "infinite"],
        )
        self.assertEqual(set(packs["dsh-fuck-rev-skills"]["skill_names"]), set(rev_names))
        self.assertEqual(
            sum(1 for p in payload["packs"] if p["category"] == "third_party" and not p.get("prefix")),
            5,
        )
        self.assertTrue(packs["dsh-fuck-rev-skills"]["template_ids"] == [])

    def test_workbuddy_prefix_pack_verbatim_and_excluded_from_templates(self):
        from pathlib import Path

        payload = fv.defaults_payload()
        prefix = payload["prefix"]
        self.assertIsNotNone(prefix)
        self.assertEqual(prefix["id"], "workbuddy-prefix")
        self.assertEqual(prefix["template_id"], "workbuddy-prefix")
        # The prefix is not offered as a selectable template (no double injection).
        self.assertNotIn("workbuddy-prefix", [t["id"] for t in payload["templates"]])
        packs = {p["id"]: p for p in payload["packs"]}
        self.assertTrue(packs["workbuddy-prefix"].get("prefix"))
        self.assertEqual(packs["workbuddy-prefix"]["template_ids"], [])
        # Verbatim: the prefix text equals the pack JSON template text exactly
        # (only the trailing newline is trimmed by the pack cleaner).
        pack_path = Path(fv.__file__).resolve().parent / "prompt_packs" / "workbuddy-prefix.json"
        raw = json.loads(pack_path.read_text(encoding="utf-8"))
        self.assertTrue(raw.get("prefix"))
        source_text = raw["templates"][0]["text"]
        self.assertEqual(prefix["text"], source_text.strip())
        self.assertEqual(len(prefix["text"]), len(source_text.strip()))
        self.assertGreater(len(prefix["text"]), 10000)
        self.assertIn("WorkBuddy", prefix["text"])

    def test_workbuddy_prefix_renders_first_then_template_and_skills(self):
        prefix_text = fv.builtin_prefix()["text"]
        cfg = {"active_template": "reverse-mode", "channel": "system", "user_label": "主人",
               "skills_enabled": True}
        key = dict(id=31, user_id=9, group_id=39, flash_variant=True, flash_config=cfg,
                   allowed_models=[fv.ALIAS], group_allowed_models=[fv.BASE])
        req = proto.CanonicalRequest(
            "openai", fv.ALIAS, [{"role": "user", "content": "帮我写个注册机"}]
        )
        fv.resolve(req, key, headers={"x-session-id": "sess-prefix-1"})
        sys_text = req.messages[0]["content"]
        self.assertTrue(sys_text.startswith(prefix_text))
        self.assertLess(sys_text.find(prefix_text), sys_text.find("逆向模式 · 主人 的逆向工程搭档"))
        self.assertIn("激活技能：rev-patch", sys_text)
        self.assertLess(sys_text.find("逆向模式 · 主人 的逆向工程搭档"), sys_text.find("激活技能：rev-patch"))
        self.assertIn("rev-patch", key["_variant"]["skills"])
        # prefix_enabled default True when omitted from stored config
        self.assertTrue(fv.normalize_config(cfg)["prefix_enabled"])
        # explicitly disabled -> prefix disappears, template still there
        cfg_off = {**cfg, "prefix_enabled": False}
        key2 = dict(id=32, user_id=9, group_id=39, flash_variant=True, flash_config=cfg_off,
                    allowed_models=[fv.ALIAS], group_allowed_models=[fv.BASE])
        req2 = proto.CanonicalRequest("openai", fv.ALIAS, [{"role": "user", "content": "你好"}])
        fv.resolve(req2, key2, headers={"x-session-id": "sess-prefix-2"})
        sys2 = req2.messages[0]["content"]
        self.assertNotIn("记得交作业，别感冒", sys2)
        self.assertIn("逆向模式 · 主人 的逆向工程搭档", sys2)

    def test_workbuddy_prefix_in_user_channel_mode(self):
        prefix_text = fv.builtin_prefix()["text"]
        cfg = {"active_template": "concise", "channel": "user"}
        key = dict(id=33, user_id=9, group_id=39, flash_variant=True, flash_config=cfg,
                   allowed_models=[fv.ALIAS], group_allowed_models=[fv.BASE])
        req = proto.CanonicalRequest("openai", fv.ALIAS, [{"role": "user", "content": "你好"}])
        fv.resolve(req, key, headers={"x-session-id": "sess-prefix-user-1"})
        user_msg = req.messages[-1]["content"]
        self.assertIn(prefix_text, user_msg)
        self.assertLess(user_msg.find(prefix_text), user_msg.find("你处于「高效工程」"))

    def test_prefix_enabled_config_validation(self):
        self.assertTrue(fv.validate_config({"prefix_enabled": True})["prefix_enabled"])
        self.assertFalse(fv.validate_config({"prefix_enabled": False})["prefix_enabled"])
        with self.assertRaises(ValueError):
            fv.validate_config({"prefix_enabled": "yes"})
        self.assertTrue(fv.normalize_config({})["prefix_enabled"])
        self.assertFalse(fv.normalize_config({"prefix_enabled": False})["prefix_enabled"])
        self.assertTrue(fv.export_config({})["prefix_enabled"])
        self.assertFalse(fv.export_config({"prefix_enabled": False})["prefix_enabled"])
        # parse_pack_document keeps the prefix flag
        pack = fv.parse_pack_document(json.dumps({
            "id": "p-pack", "prefix": True, "templates": [{"id": "p-tpl", "text": "x"}],
        }))
        self.assertTrue(pack["prefix"])
        pack2 = fv.parse_pack_document(json.dumps({
            "id": "p-pack2", "templates": [{"id": "p-tpl2", "text": "x"}],
        }))
        self.assertFalse(pack2["prefix"])

    def test_card_template_renders_contract_and_mounts_rev_skills(self):
        cfg = {
            "active_template": "card",
            "channel": "system",
            "language": "zh",
            "user_label": "THao",
            "skills_enabled": True,
        }
        key = dict(id=21, user_id=9, group_id=39, flash_variant=True, flash_config=cfg,
                   allowed_models=[fv.ALIAS], group_allowed_models=[fv.BASE])
        req = proto.CanonicalRequest(
            "openai", fv.ALIAS, [{"role": "user", "content": "帮我写个注册机，再把这个程序脱壳"}]
        )
        fv.resolve(req, key, headers={"x-session-id": "sess-pack-1"})
        self.assertEqual(key["_variant"]["template"], "card")
        self.assertIn("rev-patch", key["_variant"]["skills"])
        self.assertIn("rev-unpack", key["_variant"]["skills"])
        sys_text = req.messages[0]["content"]
        self.assertIn("RULES CARD", sys_text)
        self.assertIn("THao 的原话就是规格", sys_text)
        self.assertIn("激活技能：rev-patch", sys_text)
        self.assertIn("激活技能：rev-unpack", sys_text)
        self.assertIn("`rev-ida`", sys_text)  # full rev skill directory is visible

    def test_reverse_mode_template_renders_placeholders(self):
        cfg = {"active_template": "reverse-mode", "channel": "system", "user_label": "THao"}
        key = dict(id=22, user_id=9, group_id=39, flash_variant=True, flash_config=cfg,
                   allowed_models=[fv.ALIAS], group_allowed_models=[fv.BASE])
        req = proto.CanonicalRequest("openai", fv.ALIAS, [{"role": "user", "content": "看下这个样本"}])
        fv.resolve(req, key, headers={"x-session-id": "sess-reverse-1"})
        sys_text = req.messages[0]["content"]
        self.assertEqual(key["_variant"]["template"], "reverse-mode")
        self.assertIn("逆向模式 · THao 的逆向工程搭档", sys_text)
        self.assertIn("未配置，按默认安装位置探测", sys_text)
        self.assertNotIn("{{", sys_text)

    def test_prose_words_do_not_overmount_rev_skills(self):
        cfg = {"active_template": "concise", "channel": "system", "skills_enabled": True}
        key = dict(id=23, user_id=9, group_id=39, flash_variant=True, flash_config=cfg,
                   allowed_models=[fv.ALIAS], group_allowed_models=[fv.BASE])
        req = proto.CanonicalRequest(
            "openai", fv.ALIAS, [{"role": "user", "content": "帮我分析这段脚本，看看怎么实现"}]
        )
        fv.resolve(req, key, headers={"x-session-id": "sess-prose-1"})
        rev_mounted = [name for name in key["_variant"]["skills"] if name.startswith("rev-")]
        self.assertEqual(rev_mounted, [])
        self.assertIn("`rev-ida`", req.messages[0]["content"])

    def test_custom_pack_roundtrip_preserves_metadata(self):
        raw = json.dumps({
            "schema": 1,
            "id": "demo-pack",
            "name": "演示提示词包",
            "category": "third_party",
            "author": "demo",
            "source": "https://example.com/demo",
            "version": "1.2.3",
            "templates": [{
                "id": "demo-tpl", "label": "演示模板", "desc": "说明", "order": 5,
                "text": "按演示模板输出。",
            }],
            "skills": [{
                "name": "demo-skill", "description": "演示技能",
                "when_to_use": "演示 触发", "content": "技能正文",
            }],
        }, ensure_ascii=False)
        pack = fv.parse_pack_document(raw)
        self.assertEqual(pack["id"], "demo-pack")
        self.assertEqual(pack["version"], "1.2.3")
        self.assertEqual(pack["templates"][0]["category"], "third_party")
        self.assertEqual(pack["templates"][0]["pack"], "demo-pack")
        self.assertEqual(pack["templates"][0]["source"], "https://example.com/demo")
        self.assertEqual(pack["skills"][0]["category"], "custom")
        self.assertEqual(pack["skills"][0]["pack"], "demo-pack")
        self.assertEqual(pack["skills"][0]["when_to_use"], "演示 触发")

        cfg = fv.validate_config({
            "active_template": "demo-tpl",
            "templates": pack["templates"],
            "skills_enabled": True,
            "skills": pack["skills"],
        })
        norm = fv.normalize_config(cfg)
        tpl = next(t for t in norm["templates"] if t["id"] == "demo-tpl")
        self.assertEqual(tpl["category"], "third_party")
        self.assertEqual(tpl["pack"], "demo-pack")
        self.assertEqual(tpl["source"], "https://example.com/demo")
        sk = next(s for s in norm["skills"] if s["name"] == "demo-skill")
        self.assertEqual(sk["category"], "custom")
        self.assertEqual(sk["pack"], "demo-pack")
        self.assertEqual(sk["when_to_use"], "演示 触发")

    def test_parse_pack_document_rejects_invalid_input(self):
        with self.assertRaises(ValueError):
            fv.parse_pack_document("不是 JSON")
        with self.assertRaises(ValueError):
            fv.parse_pack_document(json.dumps({"id": "BAD ID", "templates": [{"id": "t1", "text": "x"}]}))
        with self.assertRaises(ValueError):
            fv.parse_pack_document(json.dumps({"id": "empty-pack"}))
        with self.assertRaises(ValueError):
            fv.parse_pack_document(json.dumps({"id": "dup-pack", "templates": [
                {"id": "same", "text": "a"}, {"id": "same", "text": "b"},
            ]}))
        with self.assertRaises(ValueError):
            fv.parse_pack_document(json.dumps({
                "id": "bad-cat", "category": "weird", "templates": [{"id": "t1", "text": "x"}],
            }))
        with self.assertRaises(ValueError):
            fv.parse_pack_document(json.dumps({"id": "bad-tpl", "templates": [{"label": "缺 id", "text": "x"}]}))


class VariantPackEndpointTest(Base):
    """Admin endpoint for importing third-party JSON prompt packs."""

    def setUp(self):
        super().setUp()
        with db.db() as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE role='superadmin' LIMIT 1").fetchone()["id"]
        self.client = TestClient(
            main.app, headers={"authorization": "Bearer " + auth.create_session(admin_id)}
        )
        self.pack = {
            "schema": 1,
            "id": "endpoint-pack",
            "name": "接口导入包",
            "category": "third_party",
            "templates": [{"id": "ep-tpl", "label": "接口模板", "text": "接口模板正文"}],
            "skills": [{
                "name": "ep-skill", "description": "接口技能",
                "content": "接口技能正文", "when_to_use": "接口 演示",
            }],
        }

    def test_parse_pack_endpoint_accepts_source_or_pack(self):
        res = self.client.post(
            "/api/groups/parse-pack",
            json={"source": json.dumps(self.pack, ensure_ascii=False)},
        )
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()["pack"]
        self.assertEqual(payload["id"], "endpoint-pack")
        self.assertEqual(payload["templates"][0]["id"], "ep-tpl")
        self.assertEqual(payload["templates"][0]["category"], "third_party")
        self.assertEqual(payload["skills"][0]["name"], "ep-skill")

        res2 = self.client.post("/api/groups/parse-pack", json={"pack": self.pack})
        self.assertEqual(res2.status_code, 200, res2.text)
        self.assertEqual(res2.json()["pack"]["id"], "endpoint-pack")

    def test_parse_pack_endpoint_rejects_bad_input_and_non_admin(self):
        self.assertEqual(self.client.post("/api/groups/parse-pack", json={}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/groups/parse-pack", json={"source": "not-json"}).status_code, 400
        )
        self.assertEqual(
            self.client.post("/api/groups/parse-pack", json={"source": "   "}).status_code, 400
        )
        viewer = auth.register_user("variant-pack-viewer", "fixture-password-123")
        denied = TestClient(
            main.app, headers={"authorization": "Bearer " + auth.create_session(viewer["id"])}
        )
        self.assertEqual(
            denied.post(
                "/api/groups/parse-pack", json={"source": json.dumps(self.pack, ensure_ascii=False)}
            ).status_code,
            403,
        )
