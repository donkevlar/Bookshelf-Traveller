import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
import subscription_task


class TestFinishedNotifications(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = subscription_task.SQLiteTaskDatabase(str(Path(directory.name) / 'tasks.db'))
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        await self.db.create_tasks_table()
        await self.db.create_task_locks_table()
        await self.db.create_message_tracking_table()

    async def test_finished_notification_retries_rejected_send_and_edit(self):
        await self.db.insert_data(7, 11, 'finished-book-check', 'Library', 'test-token')
        for failure in ('send', 'edit'):
            with self.subTest(failure=failure):
                book_id = 'finished-' + failure
                message = SimpleNamespace(edit=AsyncMock(
                    side_effect=OSError('edit rejected') if failure == 'edit' else None))
                channel = SimpleNamespace(send=AsyncMock(return_value=message,
                    side_effect=OSError('send rejected') if failure == 'send' else None))
                bot = SimpleNamespace(fetch_channel=AsyncMock(return_value=channel))
                extension = object.__new__(subscription_task.SubscriptionTask)
                extension.bot = bot
                subscription_task.SubscriptionTask.__init__(extension, bot)
                extension.getFinishedBooks = AsyncMock(return_value=[{
                    'libraryItemId': book_id, 'displayTitle': 'One',
                    'finishedAt': 1, 'username': 'Reader',
                }])
                extension.FinishedBookEmbeds = AsyncMock(return_value=[
                    subscription_task.Embed(title='One')])
                # Invoke the existing SDK Task normally without starting its timer.
                with patch.object(subscription_task, 'task_db', self.db, create=True), \
                        patch.dict(os.environ, {'bookshelfToken': 'test-token'}):
                    await extension.finishedBookTask(extension)
                    self.assertFalse(await self.db.has_message_been_sent(11, book_id, 'finished-book'))
                    self.assertFalse(await self.db.check_lock_owner('finished-book-check-execution'))
                    channel.send.side_effect = None
                    message.edit.side_effect = None
                    await extension.finishedBookTask(extension)
                    self.assertTrue(await self.db.has_message_been_sent(11, book_id, 'finished-book'))
                    await extension.finishedBookTask(extension)
                self.assertEqual(channel.send.await_count, 2)
                self.assertEqual(message.edit.await_count, 1 if failure == 'send' else 2)
                self.assertFalse(await self.db.check_lock_owner('finished-book-check-execution'))


if __name__ == '__main__':
    unittest.main()
