"""Native administration commands, with no Discord or Audiobookshelf requests."""
import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import discord
from discord import app_commands
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))


class TestAdministration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none(), owner_ids={10})
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.close)
        await self.bot.load_extension('administration')
        self.module = importlib.import_module('administration')
        self.cog = self.bot.get_cog('ABSAdmin')
        self.interaction = SimpleNamespace(
            client=self.bot,
            user=SimpleNamespace(id=10, name='owner', accent_color=None),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), is_done=Mock(return_value=False)),
            followup=SimpleNamespace(send=AsyncMock()))

    def command(self, name):
        return self.bot.tree.get_command(name)

    async def test_registration_and_wire_options(self):
        expected = {
            'user-search': [('name', True, 'enter a valid username')],
            'add-user': [('name', True, 'enter a valid username'),
                         ('password', True, 'enter a unique password, note: CHANGE THIS LATER'),
                         ('user_type', True, 'select user type'),
                         ('email', False, 'enter a valid email address')],
            'book-list-csv': [('library_name', True, 'enter a valid library name')],
            'test-connection': [],
        }
        self.assertEqual({command.name for command in self.bot.tree.get_commands()}, set(expected))
        for name, options in expected.items():
            command = self.command(name)
            self.assertIsInstance(command, app_commands.Command)
            self.assertIs(command.binding, self.cog)
            self.assertEqual([(p.name, p.required, p.description) for p in command.parameters], options)
            self.assertTrue(all(p.type == discord.AppCommandOptionType.string for p in command.parameters))
        for name, option in [('user-search', 'name'), ('add-user', 'user_type'),
                             ('book-list-csv', 'library_name')]:
            parameter = next(p for p in self.command(name).parameters if p.name == option)
            self.assertTrue(parameter.autocomplete)
        await self.bot.unload_extension('administration')
        self.assertEqual(self.bot.tree.get_commands(), [])

    async def test_autocomplete_filters_and_caps_native_choices(self):
        libraries = {f'Audio {index}': (f'id-{index}', False) for index in range(30)}
        libraries['Other'] = ('other', False)
        with patch.object(self.module.c, 'bookshelf_libraries', AsyncMock(return_value=libraries)):
            choices = await self.cog.autocomplete_library_csv(self.interaction, 'aUDIO')
        self.assertEqual(len(choices), 25)
        self.assertTrue(all(isinstance(choice, app_commands.Choice) for choice in choices))
        self.assertEqual(choices[0].value, 'id-0')
        choices = await self.cog.autocomplete_user_search_type(self.interaction, 'UE')
        self.assertEqual([(choice.name, choice.value) for choice in choices], [('Guest', 'guest')])
        with patch.object(self.module.c, 'bookshelf_search_users',
                          AsyncMock(return_value=(True, 'Alice', '1', 'today', True))) as search:
            choices = await self.cog.user_search_autocomplete(self.interaction, 'ALI')
            self.assertEqual([(p.name, p.value) for p in choices], [('Alice', 'Alice')])
            search.assert_awaited_once_with('ALI')
            self.assertEqual(await self.cog.user_search_autocomplete(self.interaction, 'Bob'), [])
        with patch.object(self.module.c, 'bookshelf_search_users', AsyncMock(return_value=None)):
            self.assertEqual(await self.cog.user_search_autocomplete(self.interaction, 'missing'), [])

    async def test_search_awaits_api_and_sends_native_embed(self):
        with patch.object(self.module.c, 'bookshelf_search_users',
                          AsyncMock(return_value=(True, 'Alice', 'id', 'today', True))) as search:
            await self.command('user-search').callback(self.cog, self.interaction, 'Alice')
        search.assert_awaited_once_with('Alice')
        kwargs = self.interaction.response.send_message.await_args.kwargs
        self.assertIsInstance(kwargs['embed'], discord.Embed)
        self.assertEqual(kwargs['embed'].title, 'User Info | Alice')
        self.assertEqual(kwargs['ephemeral'], self.module.EPHEMERAL_OUTPUT)
        self.interaction.followup.send.assert_not_awaited()

    async def test_missing_user_sends_initial_response(self):
        with patch.object(self.module.c, 'bookshelf_search_users', AsyncMock(return_value=None)):
            await self.command('user-search').callback(self.cog, self.interaction, 'missing')
        self.assertIn('Could not find that user', self.interaction.response.send_message.await_args.args[0])
        self.interaction.followup.send.assert_not_awaited()

    async def test_create_user_notifies_cached_application_owner(self):
        owner = SimpleNamespace(send=AsyncMock())
        with patch.object(type(self.bot), 'application', new_callable=PropertyMock,
                          return_value=SimpleNamespace(owner=owner)), \
                patch.object(self.bot, 'application_info', AsyncMock()) as application_info, \
                patch.object(self.module.c, 'bookshelf_create_user',
                             AsyncMock(return_value=('id', 'Alice'))) as create:
            await self.command('add-user').callback(self.cog, self.interaction, 'Alice', 'secret', 'guest', 'a@example.test')
        create.assert_awaited_once_with('Alice', 'secret', 'guest', email='a@example.test')
        self.assertTrue(self.interaction.response.send_message.await_args.kwargs['ephemeral'])
        owner.send.assert_awaited_once()
        application_info.assert_not_awaited()

    async def test_create_user_fetches_application_when_not_cached(self):
        owner = SimpleNamespace(send=AsyncMock())
        with patch.object(type(self.bot), 'application', new_callable=PropertyMock, return_value=None), \
                patch.object(self.bot, 'application_info',
                             AsyncMock(return_value=SimpleNamespace(owner=owner))) as application_info, \
                patch.object(self.module.c, 'bookshelf_create_user', AsyncMock(return_value=('id', 'Alice'))):
            await self.command('add-user').callback(self.cog, self.interaction, 'Alice', 'secret', 'user')
        application_info.assert_awaited_once_with()
        owner.send.assert_awaited_once()

    async def test_notification_failure_does_not_repeat_initial_response(self):
        owner = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError('denied')))
        self.interaction.response.is_done.return_value = True
        with patch.object(type(self.bot), 'application', new_callable=PropertyMock,
                          return_value=SimpleNamespace(owner=owner)), \
                patch.object(self.module.c, 'bookshelf_create_user', AsyncMock(return_value=('id', 'Alice'))):
            await self.command('add-user').callback(self.cog, self.interaction, 'Alice', 'secret', 'user')
        self.interaction.response.send_message.assert_awaited_once()
        self.interaction.followup.send.assert_awaited_once()

    async def test_csv_defers_then_sends_native_file(self):
        attachments = []
        async def send(**kwargs):
            attachments.append(kwargs['file'])
            self.assertIsInstance(kwargs['file'], discord.File)
            self.assertEqual(kwargs['file'].fp.read(), b'title\nExample\n')
        self.interaction.followup.send.side_effect = send
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'books.csv').write_bytes(b'title\nExample\n')
            with patch.object(self.module.c, 'bookshelf_library_csv', AsyncMock()) as export, \
                    patch.object(self.module.os, 'getcwd', return_value=directory):
                await self.command('book-list-csv').callback(self.cog, self.interaction, 'library-id')
        export.assert_awaited_once_with('library-id')
        self.interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        self.interaction.response.send_message.assert_not_awaited()
        self.assertEqual(self.interaction.followup.send.await_args.kwargs['ephemeral'], self.module.EPHEMERAL_OUTPUT)
        self.assertEqual(len(attachments), 1)
        self.assertTrue(attachments[0].fp.closed)

    async def test_csv_send_failure_closes_the_attachment(self):
        attachments = []
        async def send(*args, **kwargs):
            if 'file' in kwargs:
                attachments.append(kwargs['file'])
                self.assertIsInstance(kwargs['file'], discord.File)
                self.assertFalse(kwargs['file'].fp.closed)
                raise RuntimeError('synthetic send failure')
        self.interaction.followup.send.side_effect = send
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'books.csv').write_bytes(b'title\nExample\n')
            with patch.object(self.module.c, 'bookshelf_library_csv', AsyncMock()), \
                    patch.object(self.module.os, 'getcwd', return_value=directory):
                await self.command('book-list-csv').callback(self.cog, self.interaction, 'library-id')
        self.assertEqual(len(attachments), 1)
        self.assertTrue(attachments[0].fp.closed)
        self.assertEqual(self.interaction.followup.send.await_count, 2)
        self.assertEqual(self.interaction.followup.send.await_args.args,
                         ('Could not complete this at the moment, please try again later.',))

    async def test_csv_failure_uses_followup(self):
        with patch.object(self.module.c, 'bookshelf_library_csv', AsyncMock(side_effect=RuntimeError('unavailable'))):
            await self.command('book-list-csv').callback(self.cog, self.interaction, 'library-id')
        self.interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        self.interaction.followup.send.assert_awaited_once()
        self.interaction.response.send_message.assert_not_awaited()

    async def test_connection_keeps_api_owner(self):
        with patch.object(self.module.c, 'bookshelf_test_connection', Mock(return_value=200)) as connection:
            await self.command('test-connection').callback(self.cog, self.interaction)
        connection.assert_called_once_with()
        self.assertIn('status: 200', self.interaction.response.send_message.await_args.args[0])

    async def test_attached_native_check_denies_non_owner(self):
        self.interaction.user.id = 20
        with patch.object(self.module.s, 'OWNER_ONLY', True):
            for command in self.bot.tree.get_commands():
                self.assertIn(self.module.ownership_check, command.checks)
                self.assertFalse(await command._check_can_run(self.interaction))
        with patch.object(self.module.s, 'OWNER_ONLY', False):
            self.assertTrue(await self.command('add-user')._check_can_run(self.interaction))

        with patch.object(self.module.s, 'OWNER_ONLY', True), \
                patch.object(self.module.c, 'bookshelf_create_user', AsyncMock()) as create:
            with self.assertRaises(app_commands.CheckFailure):
                await self.command('add-user')._invoke_with_namespace(self.interaction, SimpleNamespace())
        create.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
