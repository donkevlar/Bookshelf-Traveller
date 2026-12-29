"""Offline native SDK registration and lifecycle, with a real task database."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Scripts'))


class SubscriptionDiscordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none(), owner_id=7)
        await self.bot._async_setup_hook()
        self.ready = asyncio.Event()
        self.bot.wait_until_ready = self.ready.wait
        self.bot.fetch_channel = AsyncMock(side_effect=AssertionError('unexpected channel request'))
        self.bot.fetch_user = AsyncMock(side_effect=AssertionError('unexpected user request'))
        self.bot.application_info = AsyncMock(side_effect=AssertionError('unexpected application request'))
        # load_extension executes a fresh module. Patch its database factory while
        # add_cog is called, rather than patching a separately imported old module.
        add_cog = self.bot.add_cog

        async def add_with_database(cog):
            self.module = sys.modules[cog.__module__]
            path = os.path.join(self.directory.name, 'tasks.db')
            with patch.object(self.module, 'create_task_database',
                              side_effect=lambda: self.module.SQLiteTaskDatabase(path)):
                await add_cog(cog)

        with patch.object(self.bot, 'add_cog', side_effect=add_with_database):
            await self.bot.load_extension('subscription_task')
        self.cog = self.bot.get_cog('SubscriptionTask')
        self.db = self.module.task_db

    async def asyncTearDown(self):
        if 'subscription_task' in self.bot.extensions:
            await self.bot.unload_extension('subscription_task')
        await self.bot.close()
        self.directory.cleanup()

    def interaction(self, user_id=7):
        return SimpleNamespace(user=SimpleNamespace(id=user_id, accent_color=None),
                               client=self.bot,
                               response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(),
                                                        is_done=lambda: True),
                               followup=SimpleNamespace(send=AsyncMock()))

    async def test_registration_options_and_owner_authority(self):
        commands_by_name = {command.name: command for command in self.bot.tree.get_commands()}
        self.assertEqual(set(commands_by_name),
                         {'new-book-check', 'setup-tasks', 'remove-task', 'active-tasks'})
        setup = commands_by_name['setup-tasks']
        self.assertTrue(setup.guild_only)
        self.assertEqual([parameter.name for parameter in setup.parameters],
                         ['task', 'channel', 'user', 'server_name', 'color'])
        self.assertEqual(setup.parameters[1].type, discord.AppCommandOptionType.channel)
        self.assertEqual([parameter.required for parameter in setup.parameters],
                         [True, True, True, True, False])
        for name in ('setup-tasks', 'remove-task'):
            check = commands_by_name[name].checks[0]
            self.assertTrue(await check(self.interaction()))
            self.assertFalse(await check(self.interaction(8)))
        self.assertEqual(self.cog.newBookTask.minutes, 5)
        self.assertEqual(self.cog.finishedBookTask.minutes, 5)

    async def test_offline_extension_does_not_wait_for_gateway_or_send(self):
        await asyncio.sleep(0)
        self.assertFalse(self.cog._startup_task.done())
        self.assertFalse(self.cog.newBookTask.is_running())
        self.assertFalse(self.cog.finishedBookTask.is_running())
        self.bot.application_info.assert_not_awaited()
        self.bot.fetch_user.assert_not_awaited()
        self.bot.fetch_channel.assert_not_awaited()
        startup = self.cog._startup_task
        await self.bot.unload_extension('subscription_task')
        self.assertTrue(startup.done())
        self.assertIsNone(self.module.task_db)
        self.assertEqual(self.bot.tree.get_commands(), [])

    async def test_periodic_waiters_are_cancelled_and_joined(self):
        self.cog.newBookTask.start()
        self.cog.finishedBookTask.start()
        pending = [self.cog.newBookTask.get_task(), self.cog.finishedBookTask.get_task()]
        await asyncio.sleep(0)
        self.bot.fetch_channel.assert_not_awaited()
        await self.bot.unload_extension('subscription_task')
        self.assertTrue(all(task.done() for task in pending))

    async def test_startup_runs_once_across_readiness_changes(self):
        await self.db.insert_version(self.module.s.versionNumber)
        await self.db.insert_data(7, 11, 'new-book-check', 'Library', 'test-token')
        await self.db.insert_data(7, 12, 'finished-book-check', 'Library', 'test-token')
        owner = SimpleNamespace(send=AsyncMock())
        self.bot.application_info = AsyncMock(return_value=SimpleNamespace(owner=owner))
        with patch.object(self.cog.newBookTask, 'start') as new_start, \
                patch.object(self.cog.finishedBookTask, 'start') as finished_start:
            self.ready.set()
            await self.cog._startup_task
            self.ready.clear()
            self.ready.set()
            await asyncio.sleep(0)
            new_start.assert_called_once()
            finished_start.assert_called_once()

    async def test_autocomplete_uses_loaded_module_and_string_ids(self):
        await self.db.insert_data(7, 11, 'new-book-check', 'Library', 'test-token')
        self.bot.fetch_channel = AsyncMock(return_value=SimpleNamespace(name='books'))
        result = await self.cog.remove_task_auto_comp(self.interaction(), 'books')
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], discord.app_commands.Choice)
        self.assertIsInstance(result[0].value, str)
        self.assertEqual(await self.cog.remove_task_auto_comp(self.interaction(8), ''), [])
        colors = await self.cog.color_embed_bookcheck(self.interaction(), 'purple')
        self.assertEqual([(choice.name, choice.value) for choice in colors], [('Purple', '3')])
        tasks = await self.cog.auto_com_task(self.interaction(), 'finished')
        self.assertEqual([choice.value for choice in tasks], ['2'])

    async def test_command_callback_removes_real_database_row(self):
        await self.db.insert_data(7, 11, 'new-book-check', 'Library', 'test-token')
        rows = await self.db.search_task_db(discord_id=7)
        interaction = self.interaction()
        await self.cog.remove_task_command.callback(self.cog, interaction, str(rows[0][2]))
        self.assertEqual(await self.db.search_task_db(discord_id=7), [])
        interaction.response.send_message.assert_awaited_once_with(
            'Successfully removed task!', ephemeral=True)

    async def test_book_callback_uses_existing_pagination_view(self):
        interaction = self.interaction()
        pages = [discord.Embed(title='A'), discord.Embed(title='B')]
        with patch.object(self.module, 'newBookList', AsyncMock(return_value=[{'id': 'a'}, {'id': 'b'}])), \
                patch.object(self.cog, 'NewBookCheckEmbed', AsyncMock(return_value=pages)), \
                patch.object(self.module.PaginationView, 'send', new_callable=AsyncMock) as send:
            await self.cog.newBookCheck.callback(self.cog, interaction, 10, None)
        send.assert_awaited_once_with(interaction, ephemeral=True)

    async def test_grouped_notification_uploads_distinct_covers_and_closes_buffers(self):
        originals = [discord.Embed(title='A'), discord.Embed(title='B')]
        for edit in (False, True):
            with self.subTest(edit=edit):
                message = SimpleNamespace(edit=AsyncMock())
                destination = SimpleNamespace(send=AsyncMock(return_value=message))
                with patch.object(self.module.c, 'bookshelf_cover_bytes',
                                  AsyncMock(return_value=(b'cover', 'image/png'))) as covers:
                    await self.cog.send_book_notification(
                        destination, 'Books', originals, ['a', 'b'], edit=edit)
                self.assertEqual([call.args[0] for call in covers.await_args_list], ['a', 'b'])
                payload = message.edit.call_args.kwargs if edit else destination.send.call_args.kwargs
                files = payload['attachments' if edit else 'files']
                self.assertEqual(len({file.filename for file in files}), 2)
                for file, embed in zip(files, payload['embeds'], strict=True):
                    self.assertIsInstance(file, discord.File)
                    self.assertEqual(embed.image.url, 'attachment://' + file.filename)
                    self.assertTrue(file.fp.closed)
                self.assertTrue(all(embed.image.url is None for embed in originals))

    async def test_notification_failure_closes_every_owned_upload(self):
        import ui_components
        for edit in (False, True):
            with self.subTest(edit=edit):
                owned = []
                native_file = discord.File

                def file(*args, **kwargs):
                    upload = native_file(*args, **kwargs)
                    owned.append(upload)
                    return upload

                message = SimpleNamespace(edit=AsyncMock(side_effect=RuntimeError('Rejected edit')))
                destination = SimpleNamespace(send=AsyncMock(
                    return_value=message, side_effect=None if edit else RuntimeError('Rejected send')))
                with patch.object(self.module.c, 'bookshelf_cover_bytes',
                                  AsyncMock(return_value=(b'cover', 'image/png'))), \
                        patch.object(ui_components, 'File', side_effect=file):
                    with self.assertRaises(RuntimeError):
                        await self.cog.send_book_notification(destination, 'Books',
                            [discord.Embed(title='A'), discord.Embed(title='B')], ['a', 'b'], edit=edit)
                self.assertEqual(len(owned), 2)
                self.assertTrue(all(upload.fp.closed for upload in owned))

    async def test_optional_artwork_failure_still_delivers_notification(self):
        destination = SimpleNamespace(send=AsyncMock())
        with patch.object(self.module.c, 'bookshelf_cover_bytes',
                          AsyncMock(side_effect=RuntimeError('Unavailable artwork'))):
            await self.cog.send_book_notification(destination, 'Books', [discord.Embed(title='A')], ['a'])
        payload = destination.send.call_args.kwargs
        self.assertEqual(payload['files'], [])
        self.assertEqual(payload['embeds'][0].title, 'A')
        self.assertIsNone(payload['embeds'][0].image.url)

    async def test_bound_notification_loops_keep_credentials_when_finished_books_return_first(self):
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
            await self.module.c.bookshelf_conn('/libraries', GET=True)
            return []

        pending = []
        with self.assertLogs('bot', level='DEBUG') as logs, \
                patch.dict(os.environ, {'bookshelfToken': 'synthetic-default',
                                     'bookshelfURL': 'https://fixture.invalid'}), \
                patch.object(self.module, 'newBookList', side_effect=new_books), \
                patch.object(self.cog, 'getFinishedBooks', side_effect=finished_books), \
                patch.object(httpx, 'AsyncClient', side_effect=client):
            try:
                pending.append(asyncio.create_task(self.cog.newBookTask()))
                await asyncio.wait_for(entered_new.wait(), 2)
                pending.append(asyncio.create_task(self.cog.finishedBookTask()))
                await asyncio.wait_for(entered_finished.wait(), 2)
                release_finished.set()
                await asyncio.wait_for(pending[1], 2)
                release_new.set()
                await asyncio.wait_for(pending[0], 2)
            finally:
                release_new.set()
                release_finished.set()
                await asyncio.gather(*pending, return_exceptions=True)
            await self.module.c.bookshelf_conn('/libraries', GET=True)
            self.assertEqual(os.environ['bookshelfToken'], 'synthetic-default')
        self.assertEqual(observed, [
            "Bearer synthetic-finished", "Bearer synthetic-new", "Bearer synthetic-default",
        ])
        for credential in ['synthetic-new', 'synthetic-finished', 'synthetic-default']:
            self.assertNotIn(credential, '\n'.join(logs.output))
        self.assertFalse(await self.db.check_lock_owner('new-book-check-execution'))
        self.assertFalse(await self.db.check_lock_owner('finished-book-check-execution'))

    async def test_periodic_lock_and_tracking_prevent_duplicate_channel_send(self):
        await self.db.insert_data(7, 11, 'new-book-check', 'Library', 'test-token')
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))
        self.bot.fetch_channel = AsyncMock(return_value=channel)
        books = [{'id': 'book-one', 'title': 'One'}]
        with patch.object(self.module, 'newBookList', AsyncMock(return_value=books)), \
                patch.object(self.module.c, 'bookshelf_cover_bytes', AsyncMock(return_value=None)), \
                patch.object(self.cog, 'NewBookCheckEmbed',
                             AsyncMock(return_value=[discord.Embed(title='One')])):
            await self.cog.newBookTask()
            await self.cog.newBookTask()
        channel.send.assert_awaited_once()
        self.assertTrue(await self.db.has_message_been_sent(11, 'book-one', 'new-book'))
        self.assertFalse(await self.db.check_lock_owner('new-book-check-execution'))


    async def test_finished_periodic_uses_native_embeds_and_tracking(self):
        await self.db.insert_data(7, 11, 'finished-book-check', 'Library', 'test-token')
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())))
        self.bot.fetch_channel = AsyncMock(return_value=channel)
        books = [{'libraryItemId': 'finished-one', 'displayTitle': 'One',
                  'finishedAt': 1, 'username': 'Reader'}]
        with patch.object(self.cog, 'getFinishedBooks', AsyncMock(return_value=books)), \
                patch.object(self.module.c, 'bookshelf_cover_bytes',
                             AsyncMock(return_value=(b'cover', 'image/png'))):
            await self.cog.finishedBookTask()
            await self.cog.finishedBookTask()
        channel.send.assert_awaited_once()
        embeds = channel.send.return_value.edit.call_args.kwargs['embeds']
        self.assertIsInstance(embeds[0], discord.Embed)
        self.assertTrue(await self.db.has_message_been_sent(11, 'finished-one', 'finished-book'))
        self.assertFalse(await self.db.check_lock_owner('finished-book-check-execution'))


if __name__ == '__main__':
    unittest.main()
