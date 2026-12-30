import asyncio
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
import subscription_task


class TestSubscriptionCredentials(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.module = subscription_task
        self.db = subscription_task.SQLiteTaskDatabase(str(Path(directory.name) / 'tasks.db'))
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        await self.db.create_tasks_table()
        await self.db.create_task_locks_table()
        await self.db.create_message_tracking_table()
        database = patch.object(subscription_task, 'task_db', self.db)
        database.start()
        self.addCleanup(database.stop)
        bot = SimpleNamespace()
        self.cog = object.__new__(subscription_task.SubscriptionTask)
        self.cog.bot = bot
        subscription_task.SubscriptionTask.__init__(self.cog, bot)

    async def test_overlapping_notification_tasks_keep_their_own_request_credential(self):
        await self.db.insert_data(7, 11, 'new-book-check', 'Library', 'synthetic-new')
        await self.db.insert_data(7, 12, 'finished-book-check', 'Library', 'synthetic-finished')
        self.cog.ServerNickName = 'Library'
        entered_new, entered_finished = asyncio.Event(), asyncio.Event()
        release_new, release_finished = asyncio.Event(), asyncio.Event()
        observed = []
        httpx = self.module.c.httpx
        client_type = httpx.AsyncClient

        def respond(request):
            observed.append(request.headers.get('Authorization'))
            return httpx.Response(200, json={})

        def client(**kwargs):
            return client_type(transport=httpx.MockTransport(respond), **kwargs)

        async def new_books(*args, **kwargs):
            entered_new.set()
            await release_new.wait()
            await self.module.c.bookshelf_conn('/libraries', GET=True)
            return []

        async def finished_books():
            entered_finished.set()
            await release_finished.wait()
            return []

        pending = []
        with self.assertLogs('bot', level='DEBUG') as logs, \
                patch.dict(os.environ, {'bookshelfToken': 'synthetic-default',
                                     'bookshelfURL': 'https://fixture.invalid'}), \
                patch.object(self.module, 'newBookList', side_effect=new_books), \
                patch.object(self.cog, 'getFinishedBooks', side_effect=finished_books), \
                patch.object(httpx, 'AsyncClient', side_effect=client):
            try:
                pending.append(asyncio.create_task(self.module.SubscriptionTask.newBookTask.coro(self.cog)))
                await asyncio.wait_for(entered_new.wait(), 2)
                pending.append(asyncio.create_task(self.module.SubscriptionTask.finishedBookTask.coro(self.cog)))
                await asyncio.wait_for(entered_finished.wait(), 2)
                release_new.set()
                await asyncio.wait_for(pending[0], 2)
            finally:
                release_new.set()
                release_finished.set()
                await asyncio.gather(*pending, return_exceptions=True)
            await self.module.c.bookshelf_conn('/libraries', GET=True)
            self.assertEqual(os.environ['bookshelfToken'], 'synthetic-default')
        self.assertEqual(observed, ['Bearer synthetic-new', 'Bearer synthetic-default'])
        for credential in ['synthetic-new', 'synthetic-finished', 'synthetic-default']:
            self.assertNotIn(credential, '\n'.join(logs.output))
        self.assertFalse(await self.db.check_lock_owner('new-book-check-execution'))
        self.assertFalse(await self.db.check_lock_owner('finished-book-check-execution'))
