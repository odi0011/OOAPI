import threading
import asyncio
import json
import unittest
from unittest.mock import patch
from app import test_feed, service


class FeedTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_model_and_late_subscriber(self):
        test_feed.bind(asyncio.get_running_loop())
        self.addCleanup(test_feed.bind, None)
        stream = test_feed.events()
        self.addAsyncCleanup(stream.aclose)
        await anext(stream)
        gate = threading.Event()
        def fragments(*args):
            yield {'type':'request'}
            yield {'type':'delta', 'text':'part'}
            gate.wait(2)
            yield {'type':'delta', 'text':' two'}
        def run(aid, kind, trigger, progress):
            secret = {'id': aid, 'app': 'workbuddy', 'profile': {}, 'credential': {}}
            return dict(service._model_test(secret, {'chat_prompt':'demo'}, {'model':'example'}, {}, progress), id=11)
        async def read(source):
            return json.loads((await asyncio.wait_for(anext(source), 1)).removeprefix('data: '))
        with (patch.object(service, 'run_account_job', run),
              patch.object(service.db, 'active_model_holds', return_value={}),
              patch.object(service.chat, 'chat_stream_for_account',fragments)):
            await read(stream)
            task = asyncio.create_task(asyncio.to_thread(service._broadcast_test, 9, 'schedule'))
            first = await read(stream)
            # A separate request-start event can arrive before the first delta.
            if not first['9']['done'] and first['9']['text'] == '':
                first = await read(stream)
            self.assertEqual(first['9']['text'], 'part')
            self.assertEqual(first['9']['model'], 'example')
            self.assertFalse(first['9']['done'])
            late = test_feed.events()
            await anext(late)
            self.assertEqual(await read(late), first)
            await late.aclose()
            gate.set()
            await task
            last = await read(stream)
            self.assertTrue(last['9']['done'])
            self.assertEqual(last['9']['text'], 'part two')
            self.assertEqual(last['9']['runId'],11)
            self.assertFalse(test_feed._active)
