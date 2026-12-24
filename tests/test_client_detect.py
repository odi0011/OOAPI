"""Tests for unconditional client capture, client detection, log account_id visibility, and client_icons settings."""

import asyncio
import base64
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import Request

from app import auth, client_detect, db, gateway_api, gateway_db, gateway_protocols, gateway_router, main, platform_api, platform_db, trace_store


class ClientDetectUnitTest(unittest.TestCase):
    def test_all_catalog_icons_exist(self):
        icons_dir = db.BASE_DIR / "static" / "icons" / "clients"
        self.assertTrue((icons_dir / "default.svg").is_file(), "default.svg missing")
        for cid, _name, _cat in client_detect.CLIENT_CATALOG:
            self.assertTrue((icons_dir / f"{cid}.svg").is_file(), f"Missing SVG icon for client {cid}")

    def test_detect_mainstream_clients(self):
        cases = [
            ({"user-agent": "opencode/latest/2.5.1/desktop"}, "opencode", "OpenCode", "2.5.1"),
            ({"user-agent": "claude-cli/2.1.4 (external, cli)"}, "claude-code", "Claude Code", "2.1.4"),
            ({"user-agent": "Claude-Code-UI/0.9.0"}, "claude-code-ui", "Claude Code UI", "0.9.0"),
            ({"user-agent": "Claude-Cowork/1.0"}, "claude-cowork", "Claude Cowork", "1.0"),
            ({"user-agent": "codex_cli_rs/0.25.0"}, "codex", "Codex", "0.25.0"),
            ({"originator": "codex_vscode", "user-agent": "OpenAI/JS 4.80.0"}, "codex", "Codex", "4.80.0"),
            ({"user-agent": "pi/0.4.2"}, "pi", "Pi", "0.4.2"),
            ({"user-agent": "pi-coding-agent/1.0.0"}, "pi", "Pi", "1.0.0"),
            ({"x-title": "Cline", "user-agent": "OpenAI/JS 4.70.0"}, "cline", "Cline", "4.70.0"),
            ({"http-referer": "https://kilocode.ai", "user-agent": "OpenAI/JS 4.70.0"}, "kilo-code", "Kilo Code", "4.70.0"),
            ({"x-title": "Roo Code", "user-agent": "OpenAI/JS 4.70.0"}, "roo-code", "Roo Code", "4.70.0"),
            ({"user-agent": "aider/0.82.0"}, "aider", "Aider", "0.82.0"),
            ({"user-agent": "GeminiCLI/0.1.9"}, "gemini-cli", "Gemini CLI", "0.1.9"),
            ({"user-agent": "Antigravity-CLI/1.2"}, "antigravity-cli", "Antigravity CLI", "1.2"),
            ({"user-agent": "Antigravity/1.5.0"}, "antigravity", "Antigravity", "1.5.0"),
            ({"user-agent": "Cursor/0.49.6"}, "cursor", "Cursor", "0.49.6"),
            ({"x-cursor-client-version": "0.50.1", "user-agent": "undici"}, "cursor", "Cursor", "0.50.1"),
            ({"user-agent": "TRAE-SOLO/1.1.0"}, "trae-solo", "TRAE SOLO", "1.1.0"),
            ({"user-agent": "TRAE/1.3.0"}, "trae", "TRAE", "1.3.0"),
            ({"user-agent": "WorkBuddy/2.0.1"}, "workbuddy", "WorkBuddy", "2.0.1"),
            ({"user-agent": "CodeBuddy/1.4"}, "codebuddy", "CodeBuddy", "1.4"),
            ({"user-agent": "Qoder/0.8.0"}, "qoder", "Qoder", "0.8.0"),
            ({"user-agent": "ZCode/4.2.1 ai-sdk/provider-utils/4.0.27 runtime/node.js/24", "x-title": "Z Code@electron", "http-referer": "https://zcode.z.ai"}, "zcode", "ZCode", "4.2.1"),
            ({"x-title": "Z Code@electron"}, "zcode", "ZCode", ""),
            ({"user-agent": "VSCode/1.99.0"}, "vscode", "VS Code", "1.99.0"),
            ({"user-agent": "MyCustomApp/v0.1.2"}, "", "MyCustomApp", "0.1.2"),
            ({"user-agent": "TestBot/1.0 (foo&amp;bar)"}, "", "TestBot", "1.0"),
            ({"user-agent": "KimiCode/0.5.0"}, "kimi-code", "Kimi Code", "0.5.0"),
            ({"user-agent": "Xiaomi-Code/1.0"}, "mimo-code", "MiMo Code", "1.0"),
            ({"user-agent": "MiMo-Code/1.2"}, "mimo-code", "MiMo Code", "1.2"),
            ({"user-agent": "DeepSeek-Harness/0.3"}, "deepseek-harness", "DeepSeek Harness", "0.3"),
            ({"user-agent": "T3-Code/0.2.1"}, "t3-code", "T3 Code", "0.2.1"),
            ({"user-agent": "OpenClaw/2026.2"}, "openclaw", "OpenClaw", "2026.2"),
            ({"user-agent": "Hermes-Agent/0.9"}, "hermes-agent", "Hermes Agent", "0.9"),
            ({"x-title": "Cherry Studio", "http-referer": "https://cherry-ai.com"}, "cherry-studio", "Cherry Studio", ""),
            ({"http-referer": "https://lobehub.com", "user-agent": "OpenAI/JS 4.0"}, "lobehub", "LobeHub", "4.0"),
            ({"x-title": "Open WebUI"}, "open-webui", "Open WebUI", ""),
            ({"user-agent": "Dify/1.3.0"}, "dify", "Dify", "1.3.0"),
            ({"user-agent": "n8n/1.88.0"}, "n8n", "n8n", "1.88.0"),
            ({"http-referer": "https://bolt.new"}, "bolt-new", "Bolt.new", ""),
            ({"http-referer": "https://lovable.dev"}, "lovable", "Lovable", ""),
            ({"user-agent": "OpenAI/Python 1.66.0"}, "openai-sdk", "OpenAI SDK", "1.66.0"),
            ({"user-agent": "curl/8.7.1"}, "curl", "cURL", "8.7.1"),
            ({"user-agent": "CustomAgent/3.2.1"}, "", "CustomAgent", "3.2.1"),
        ]
        for headers, exp_id, exp_name, exp_ver in cases:
            with self.subTest(headers=headers):
                res = client_detect.detect_client(headers)
                self.assertEqual(res["id"], exp_id)
                self.assertEqual(res["name"], exp_name)
                if exp_ver:
                    self.assertEqual(res["version"], exp_ver)

    def test_extract_client_redacts_secrets_and_strips_query(self):
        req = Request({
            "type": "http",
            "method": "POST",
            "http_version": "1.1",
            "headers": [
                (b"authorization", b"Bearer sk-supersecret123456"),
                (b"cookie", b"session=secretcookie"),
                (b"x-api-key", b"sk-anothersecret999"),
                (b"user-agent", b"opencode/latest/2.5.1/desktop"),
                (b"referer", b"https://opencode.ai/app?token=leaked#frag"),
                (b"x-title", b"OpenCode sk-leakedtoken12345"),
            ],
        })
        meta = client_detect.extract_client(req)
        raw_str = str(meta)
        self.assertNotIn("supersecret", raw_str)
        self.assertNotIn("secretcookie", raw_str)
        self.assertNotIn("anothersecret", raw_str)
        self.assertNotIn("leaked", raw_str)
        self.assertEqual(meta["id"], "opencode")
        self.assertEqual(meta["name"], "OpenCode")
        self.assertEqual(meta["referer"], "https://opencode.ai/app")
        self.assertEqual(meta["method"], "POST")
        self.assertEqual(meta["http"], "1.1")


class ClientCaptureAndLogsIntegrationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=directory, DB_PATH=directory / "panel.db"))
        db.init_db()
        main.notices.init()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        db.save_settings({"auth": {"registration_enabled": True, "require_email_verification": False}})
        pw = secrets.token_urlsafe(16)
        self.admin = auth.register_user("cl-admin", pw)
        self.viewer = auth.register_user("cl-user", pw)
        self.aid = db.create_account("zcode", "real-secret-account-name", {}, {})
        self.gid = gateway_db.create_group({"name": "pool-a", "members": [{"account_id": self.aid}]})["id"]
        platform_db.adjust_user_balance(self.viewer["id"], 10.0)
        self.key, self.raw_key = gateway_db.create_gateway_key(
            self.viewer["id"], {"group_id": self.gid, "name": "k1"}
        )

    def test_client_captured_even_when_content_audit_is_off(self):
        # Verify content_audit is OFF by default
        info = gateway_router.precheck_gateway_request(self.raw_key, client_ip="1.2.3.4")
        self.assertFalse(info["trace_enabled"])

        req = Request({
            "type": "http",
            "method": "POST",
            "http_version": "1.1",
            "headers": [
                (b"user-agent", b"opencode/latest/2.5.1/desktop"),
                (b"content-type", b"application/json"),
            ],
        })
        client_meta = client_detect.extract_client(req)
        hist_base, hist_members = info["_history"]
        info["_history"] = ({**hist_base, "client": client_meta}, hist_members)

        log_id = gateway_db.record_usage(
            captured=info["_history"],
            key_id=self.key["id"],
            user_id=self.viewer["id"],
            group_id=self.gid,
            account_id=self.aid,
            protocol="openai",
            model="example",
            endpoint="/v1/chat/completions",
            prompt_tokens=10,
            completion_tokens=5,
            client_ip="1.2.3.4",
        )
        # trace_store does NOT save body/messages when content_audit is off
        from fastapi.responses import JSONResponse
        trace_store.attach(JSONResponse({"ok": True}), {**info, "_log_id": log_id}, {"messages": [{"role": "user", "content": "secret"}]}, req)
        self.assertIsNone(trace_store.read_admin(log_id))

        # Non-admin log view gets account_id + client_id/client_name, NOT real account_name
        user_row = gateway_db.list_usage_logs(user_id=self.viewer["id"], is_superadmin=False)[0]
        self.assertEqual(user_row["account_id"], self.aid)
        self.assertNotIn("account_name", user_row)
        self.assertNotIn("real-secret-account-name", str(user_row))
        self.assertEqual(user_row["client_id"], "opencode")
        self.assertEqual(user_row["client_name"], "OpenCode")
        self.assertEqual(user_row["client_version"], "2.5.1")
        self.assertNotIn("client", user_row)

        # Admin log view gets real account_name, account_id, AND full client dict (for LogDetail Client tab!)
        admin_row = gateway_db.list_usage_logs(user_id=self.viewer["id"], is_superadmin=True)[0]
        self.assertEqual(admin_row["account_id"], self.aid)
        self.assertEqual(admin_row["account_name"], "real-secret-account-name")
        self.assertEqual(admin_row["client_id"], "opencode")
        self.assertEqual(admin_row["client"]["user-agent"], "opencode/latest/2.5.1/desktop")
        self.assertEqual(admin_row["client"]["method"], "POST")

        # Client facet and icon metadata work
        facets = gateway_db.usage_facets(self.viewer["id"])
        self.assertEqual(facets["client"], ["OpenCode"])
        self.assertEqual(facets["meta"]["client"]["OpenCode"], "opencode")
        self.assertIn("pool-a", facets["meta"]["group"])
        self.assertNotIn("user", facets["meta"])
        admin_facets = gateway_db.usage_facets(None)
        self.assertIn("cl-user", admin_facets["meta"]["user"])
        filtered = gateway_db.list_usage_logs(user_id=self.viewer["id"], filters={"client": "OpenCode"}, is_superadmin=False)
        self.assertEqual(len(filtered), 1)

    def test_client_icons_settings_validation_and_exposure(self):
        # Valid built-in icon mapping & PNG data URL
        tiny_png = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
        saved = db.save_settings({"client_icons": {"opencode": "cursor", "codex": tiny_png}})
        self.assertEqual(saved["client_icons"]["opencode"], "cursor")
        self.assertEqual(saved["client_icons"]["codex"], tiny_png)

        # Resetting a key to "" clears it
        saved2 = db.save_settings({"client_icons": {"opencode": ""}})
        self.assertNotIn("opencode", saved2["client_icons"])
        self.assertEqual(saved2["client_icons"]["codex"], tiny_png)

        # Invalid slug / path traversal rejected
        with self.assertRaises(ValueError):
            db.save_settings({"client_icons": {"opencode": "../etc/passwd"}})
        with self.assertRaises(ValueError):
            db.save_settings({"client_icons": {"opencode": "not-a-real-client-xyz"}})
        with self.assertRaises(ValueError):
            db.save_settings({"client_icons": {"opencode": "data:image/png;base64,notpng"}})

        # Exposed in /api/logs/my response
        req = Request({"type": "http", "method": "GET", "query_string": b"", "headers": []})
        res = platform_api.api_my_logs(req, category="usage", q="", limit=20, user=self.viewer)
        self.assertEqual(res["client_icons"]["codex"], tiny_png)

    def test_today_usage_summary_filters_strictly_to_today(self):
        # Record one log today and backdate another to yesterday
        today_id = gateway_db.record_usage(
            user_id=self.viewer["id"],
            key_id=self.key["id"],
            group_id=self.gid,
            account_id=self.aid,
            model="deepseek-flash",
            native_model="deepseek-v4.1-flash",
            native_app="workbuddy",
            protocol="openai",
            endpoint="/v1/chat/completions",
            prompt_tokens=1000,
            completion_tokens=200,
            cache_read_tokens=800,
            cache_write_tokens=0,
            cost_od=0.12,
            latency_ms=1500,
            status_code=200,
        )
        old_id = gateway_db.record_usage(
            user_id=self.viewer["id"],
            key_id=self.key["id"],
            group_id=self.gid,
            account_id=self.aid,
            model="deepseek-flash",
            native_model="deepseek-v4.1-flash",
            native_app="workbuddy",
            protocol="openai",
            endpoint="/v1/chat/completions",
            prompt_tokens=99999,
            completion_tokens=9999,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_od=1.5,
            latency_ms=5000,
            status_code=500,
        )
        with db.db() as conn:
            conn.execute("UPDATE gateway_usage_logs SET created_at = '2020-01-01 10:00:00' WHERE id = ?", (old_id,))
            conn.commit()

        res = platform_api.log_today_usage(global_view=False, user=self.viewer)
        self.assertEqual(res["today"], db.today_str())
        self.assertEqual(res["summary"]["requests"], 1)
        self.assertEqual(res["summary"]["success"], 1)
        self.assertEqual(res["summary"]["failed"], 0)
        self.assertEqual(res["summary"]["tokens"], 1200)
        self.assertAlmostEqual(res["summary"]["cost"], 0.12, places=6)
        self.assertAlmostEqual(res["summary"]["cache_hit_rate"], 80.0, places=3)
        self.assertEqual(len(res["points"]), 1)
        self.assertEqual(res["points"][0]["i"], 200)
        self.assertEqual(res["points"][0]["o"], 200)
        self.assertEqual(res["points"][0]["r"], 800)
        self.assertTrue(today_id > 0)

        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            platform_api.log_today_usage(global_view=True, user=self.viewer)
        self.assertEqual(ctx.exception.status_code, 403)

        admin_res = platform_api.log_today_usage(global_view=True, user=self.admin)
        self.assertEqual(admin_res["summary"]["requests"], 1)

    def test_user_token_milestone_aggregates_all_time_and_ranks_users(self):
        # Register a third user with 0 tokens; viewer gets 5000 tokens across 2 days; admin gets 1000
        u3 = auth.register_user("cl-third", "secret123", avatar="/static/avatars/lorelei-03.svg")
        admin_key, _ = gateway_db.create_gateway_key(self.admin["id"], {"group_id": self.gid, "name": "admin-k"})
        old_id = gateway_db.record_usage(
            user_id=self.viewer["id"], key_id=self.key["id"], group_id=self.gid, account_id=self.aid,
            model="deepseek-flash", protocol="openai", endpoint="/v1/chat/completions",
            prompt_tokens=3000, completion_tokens=500, cost_od=0.05, status_code=200,
        )
        gateway_db.record_usage(
            user_id=self.viewer["id"], key_id=self.key["id"], group_id=self.gid, account_id=self.aid,
            model="deepseek-flash", protocol="openai", endpoint="/v1/chat/completions",
            prompt_tokens=1000, completion_tokens=500, cost_od=0.02, status_code=200,
        )
        gateway_db.record_usage(
            user_id=self.admin["id"], key_id=admin_key["id"], group_id=self.gid, account_id=self.aid,
            model="deepseek-flash", protocol="openai", endpoint="/v1/chat/completions",
            prompt_tokens=800, completion_tokens=200, cost_od=0.0, status_code=200,
        )
        with db.db() as conn:
            conn.execute("UPDATE gateway_usage_logs SET created_at = '2020-01-01 08:00:00' WHERE id = ?", (old_id,))
            conn.commit()

        # Viewer beats both admin (1000) and u3 (0) -> 100% of other users
        m_viewer = platform_api.log_token_milestone(user=self.viewer)
        self.assertEqual(m_viewer["total_tokens"], 5000)
        self.assertEqual(m_viewer["total_requests"], 2)
        self.assertEqual(m_viewer["rank"], 1)
        self.assertEqual(m_viewer["total_users"], 3)
        self.assertEqual(m_viewer["beat_count"], 2)
        self.assertAlmostEqual(m_viewer["beat_pct"], 100.0, places=1)
        self.assertEqual(len(m_viewer["peer_avatars"]), 2)
        self.assertIn("/static/avatars/lorelei-03.svg", m_viewer["peer_avatars"])

        # Admin (1000) beats u3 (0) only -> 50%
        m_admin = platform_api.log_token_milestone(user=self.admin)
        self.assertEqual(m_admin["total_tokens"], 1000)
        self.assertEqual(m_admin["beat_count"], 1)
        self.assertAlmostEqual(m_admin["beat_pct"], 50.0, places=1)

        # u3 (0) beats nobody
        m_u3 = platform_api.log_token_milestone(user=u3)
        self.assertEqual(m_u3["total_tokens"], 0)
        self.assertEqual(m_u3["beat_count"], 0)
        self.assertEqual(m_u3["peer_avatars"], [])


if __name__ == "__main__":
    unittest.main()
