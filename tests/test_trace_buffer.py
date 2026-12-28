import asyncio
import gc
import unittest
import weakref
from unittest.mock import Mock, patch
from types import SimpleNamespace

from fastapi.responses import StreamingResponse
from app import trace_store as trace


class Tagged(bytes):
    pass


class Tag:
    pass


class TraceBufferTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.queue = Mock()
        for attr, value in (("_jobs", self.queue), ("_limit", 8)):
            patcher = patch.object(trace, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def stream(self, source):
        response = StreamingResponse(source, status_code=201)
        key = {"trace_enabled": True, "user_id": 1, "_log_id": 7,
               "_client": {"name": "fixture"}, "_reply": "reply"}
        self.assertIs(trace.attach(response, key, {"test": True},
                                   SimpleNamespace(_body=b"")), response)
        return response.body_iterator

    async def test_forwarding_and_queue_at_boundaries(self):
        for chunks in ((), (b"a",), (b"1234", b"5678"), (b"12345678", b"9"),
                       (b"123456789",), (b"12345678", b"9", b"", b"more")):
            with self.subTest(sizes=list(map(len, chunks))):
                self.queue.reset_mock()
                pulls = []
                async def source():
                    for i, chunk in enumerate(chunks):
                        pulls.append(i)
                        yield chunk
                it = self.stream(source())
                self.assertEqual(pulls, [])
                for i, chunk in enumerate(chunks):
                    self.assertIs(await anext(it), chunk)
                    self.assertEqual(len(pulls), i + 1)
                    self.queue.put_nowait.assert_not_called()
                with self.assertRaises(StopAsyncIteration):
                    await anext(it)
                if sum(map(len, chunks)) <= 8:
                    self.queue.put_nowait.assert_called_once_with((1, 7, {
                        "client": {"name": "fixture"}, "request": {"test": True},
                        "reply": "reply", "response": list(chunks), "status": 201}))
                else:
                    self.queue.put_nowait.assert_not_called()

    async def test_overflow_releases_prefix_before_eof(self):
        refs = []
        async def source():
            first = Tagged(b"12345678")
            first.tag = Tag()
            refs.append(weakref.ref(first.tag))
            yield first
            del first
            yield b"9"
            yield b"x"
        it = self.stream(source())
        self.assertEqual(await anext(it), b"12345678")
        self.assertEqual(await anext(it), b"9")
        self.assertEqual(await anext(it), b"x")
        gc.collect()
        self.assertIsNone(refs[0]())
        self.queue.put_nowait.assert_not_called()
        await it.aclose()

    async def test_interruptions_never_enqueue(self):
        for chunks in ((b"a",), (b"12345678", b"9")):
            for mode in ("error", "close", "cancel"):
                with self.subTest(mode=mode, sizes=list(map(len, chunks))):
                    self.queue.reset_mock()
                    waiting = asyncio.Event()
                    async def source():
                        for chunk in chunks:
                            yield chunk
                        if mode == "error":
                            raise ValueError("synthetic")
                        waiting.set()
                        await asyncio.Future()
                    raw = source()
                    it = self.stream(raw)
                    try:
                        for chunk in chunks:
                            self.assertIs(await anext(it), chunk)
                        if mode == "close":
                            await it.aclose()
                        elif mode == "error":
                            with self.assertRaisesRegex(ValueError, "synthetic"):
                                await anext(it)
                        else:
                            task = asyncio.create_task(anext(it))
                            await asyncio.wait_for(waiting.wait(), 1)
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await task
                        self.queue.put_nowait.assert_not_called()
                    finally:
                        await it.aclose()
                        await raw.aclose()
