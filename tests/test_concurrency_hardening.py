"""Regression tests for concurrency isolation, scoped PG locks, and panel storm mitigation."""
from __future__ import annotations

import asyncio
import json
import threading
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, chat, db, gateway_api, gateway_db, gateway_protocols as proto, main, pg, platform_db, providers, scheduler


class ScopedLockAndAuthTests(unittest.TestCase):
    def test_pg_lock_scope_sorts_deduplicates_and_sqlite_uses_begin_immediate(self):
        pg_calls = []

        class FakePg:
            postgres = True

            def execute(self, sql, params=()):
                pg_calls.append((sql, params))

        pg.lock_scope(FakePg(), ("group", 5), ("user", 10), ("user", 2), ("user", 10), ("host", 3))
        expected = [
            ("SELECT pg_advisory_xact_lock(?, ?)", (pg.LOCK_NAMESPACES["user"], 2)),
            ("SELECT pg_advisory_xact_lock(?, ?)", (pg.LOCK_NAMESPACES["user"], 10)),
            ("SELECT pg_advisory_xact_lock(?, ?)", (pg.LOCK_NAMESPACES["host"], 3)),
            ("SELECT pg_advisory_xact_lock(?, ?)", (pg.LOCK_NAMESPACES["group"], 5)),
        ]
        self.assertEqual(pg_calls, expected)

        sq_calls = []

        class FakeSqlite:
            postgres = False

            def execute(self, sql, params=()):
                sq_calls.append(sql)

        pg.lock_scope(FakeSqlite(), ("user", 1))
        self.assertEqual(sq_calls, ["BEGIN IMMEDIATE"])

    def test_auth_session_columns_skips_pragma_on_postgres(self):
        class FakePg:
            postgres = True

            def execute(self, *_args, **_kwargs):
                raise AssertionError("PRAGMA table_info(sessions) must not run on PostgreSQL")

        cols = auth._session_columns(FakePg())
        self.assertIn("last_seen_at", cols)
        self.assertIn("device_label", cols)

    def test_touch_session_last_seen_coalesces_concurrent_refresh_storm(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            with patch.multiple(db, DATA_DIR=root_path, DB_PATH=root_path / "panel.db"):
                db.init_db()
                user = auth.register_user("storm_user", "Pass12345!")
                token = auth.create_session(user["id"])
                token_hash = auth._token_hash(token)
                old_ts = int(time.time()) - auth.SESSION_LAST_SEEN_INTERVAL_SEC - 60
                with db.db() as conn:
                    conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (old_ts, token_hash))
                writes = 0
                write_lock = threading.Lock()
                orig_db = db.db

                def counting_db(*args, **kwargs):
                    nonlocal writes
                    with write_lock:
                        writes += 1
                    return orig_db(*args, **kwargs)

                now_ts = int(time.time())
                barrier = threading.Barrier(12)
                with patch.object(db, "db", side_effect=counting_db):
                    def worker():
                        barrier.wait()
                        auth._touch_session_last_seen(token_hash, old_ts, now_ts, user_id=user["id"])

                    threads = [threading.Thread(target=worker) for _ in range(12)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join()
                self.assertEqual(writes, 1)


class BalanceSingleflightAndSchedulerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.enterContext(patch.multiple(db, DATA_DIR=root, DB_PATH=root / "panel.db"))
        self.enterContext(patch.object(main, "_balance_cache", {}))
        self.enterContext(patch.object(main, "_balance_inflight", {}))
        db.init_db()
        gateway_db.ensure_tables()
        platform_db.ensure_tables()
        self.admin = auth.register_user("sf_admin", "AdminPass123!")
        self.aid = db.create_account("workbuddy", "sf-wb", {"token": "tok"}, {})

    def test_balance_endpoint_coalesces_concurrent_cold_probes(self):
        calls = 0
        calls_lock = threading.Lock()

        def slow_probe(_account, _proxy):
            nonlocal calls
            with calls_lock:
                calls += 1
            time.sleep(0.15)
            return {"credits": 123.45}

        with patch.object(providers, "read_balance", side_effect=slow_probe):
            barrier = threading.Barrier(8)
            results = []

            def fetch():
                barrier.wait()
                res = main.api_balance(self.aid, refresh=False, _user=self.admin)
                results.append(res)

            threads = [threading.Thread(target=fetch) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(len(results), 8)
        self.assertTrue(all(body["values"]["credits"] == 123.45 for body in results), results)
        self.assertEqual(calls, 1)

    def test_scheduler_mature_pending_skips_write_lock_when_empty(self):
        with patch.object(pg, "lock_scope", side_effect=AssertionError("lock_scope must not be called when nothing is due")):
            self.assertEqual(scheduler._mature_pending(), 0)

    def test_status_and_overview_return_valid_compact_json_response(self):
        with patch.dict(main.app.dependency_overrides, {auth.get_current_user: lambda: self.admin}):
            client = TestClient(main.app)
            self.addCleanup(client.close)
            r1 = client.get("/api/overview")
            r2 = client.get("/api/status")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r1.headers["content-type"], "application/json")
            self.assertEqual(r2.headers["content-type"], "application/json")
            self.assertIn("accounts", r1.json())
            self.assertIn("accounts", r2.json())


class StreamPoolIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_interrupts_blocked_read_and_releases_real_worker(self):
        import socket
        from types import SimpleNamespace
        first, second = socket.socketpair()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        first.settimeout(3)
        done = threading.Event()
        slots = threading.BoundedSemaphore(1)
        def stream(*args, **kwargs):
            ext = SimpleNamespace(get_extra_info=lambda key: first)
            response = SimpleNamespace(extensions={"network_stream": ext})
            with chat.stream_cancellation.get().bind(response):
                yield {"type":"delta","text":"ok"}
                if first.recv(1) == b"":
                    done.set()

        req = proto.CanonicalRequest(protocol="openai", model="deepseek-flash",
                                     messages=[{"role":"user","content":"hi"}], stream=True)
        with patch.object(chat,"chat_stream_for_account_messages",stream), patch.object(gateway_api,"_ide_slots",slots):
            source = gateway_api._stream_ide_bridge(1, req)
            await anext(source)
            self.assertFalse(slots.acquire(False))
            await source.aclose()
            self.assertTrue(await asyncio.to_thread(done.wait, 1))
            self.assertTrue(await asyncio.to_thread(slots.acquire, True, 1))

    async def test_twelve_concurrent_ide_streams_do_not_starve_default_executor(self):
        # Even with a tiny 2-thread default executor, 12 concurrent IDE streams
        # run in gateway_api._ide_stream_pool and leave asyncio.to_thread instant.
        loop = asyncio.get_running_loop()
        started = threading.Event()
        release = threading.Event()
        active = 0
        lock = threading.Lock()

        def fake_stream(_aid, _model, _messages, options=None):
            nonlocal active
            with lock:
                active += 1
                if active >= 12:
                    started.set()
            release.wait(timeout=5.0)
            yield {"type": "delta", "text": "ok"}
            yield {"type": "finish", "finish_reason": "stop"}

        tiny_default = ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(tiny_default)
        try:
            req = proto.CanonicalRequest(protocol="openai", model="deepseek-flash", messages=[{"role": "user", "content": "hi"}], stream=True)
            with patch.object(chat, "chat_stream_for_account_messages", side_effect=fake_stream):
                async def consume():
                    chunks = []
                    async for ev in gateway_api._stream_ide_bridge(1, req):
                        chunks.append(ev)
                    return chunks

                tasks = [asyncio.create_task(consume()) for _ in range(12)]
                # Wait until all 12 sync streams are simultaneously blocked in _ide_stream_pool
                for _ in range(100):
                    if started.is_set():
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(started.is_set(), "12 concurrent IDE streams did not start concurrently")

                # Verify default executor (asyncio.to_thread) responds immediately while 12 streams block
                t0 = time.monotonic()
                val = await asyncio.wait_for(asyncio.to_thread(lambda: 42), timeout=0.5)
                self.assertEqual(val, 42)
                self.assertLess(time.monotonic() - t0, 0.3)

                release.set()
                outputs = await asyncio.gather(*tasks)
                self.assertEqual(len(outputs), 12)
                self.assertTrue(all(any(ev.get("text") == "ok" for ev in out) for out in outputs))
        finally:
            release.set()
            tiny_default.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
