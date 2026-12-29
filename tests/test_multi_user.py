import unittest
import contextlib
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import sqlite3
import os
import shutil
import tempfile
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

import multi_user


class TestMultiUserDatabase(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.test_dir, 'test_user_info.db')

        # Override multi_user DB connection
        self.orig_conn = multi_user.conn
        self.orig_cursor = multi_user.cursor

        multi_user.conn = sqlite3.connect(self.db_path)
        multi_user.cursor = multi_user.conn.cursor()
        multi_user.table_create()

    def tearDown(self):
        multi_user.conn.close()
        multi_user.conn = self.orig_conn
        multi_user.cursor = self.orig_cursor
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir)

    def test_user_insertion_and_search(self):
        success = multi_user.insert_data(user="alice", token="tok_123", discord_id=1001)
        self.assertTrue(success)

        # Duplicate insert should return False
        dup_success = multi_user.insert_data(user="alice", token="tok_123", discord_id=1001)
        self.assertFalse(dup_success)

        # Search by discord ID
        results = multi_user.search_user_db(discord_id=1001)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], ("tok_123", "alice"))

        # Search by token
        user_res = multi_user.search_user_db(token="tok_123")
        self.assertEqual(user_res, ("alice",))

        # Search by username
        tok_res = multi_user.search_user_db(user="alice")
        self.assertEqual(tok_res, ("tok_123",))

    def test_user_deletion(self):
        multi_user.insert_data(user="bob", token="tok_456", discord_id=1002)
        del_success = multi_user.remove_user_db(user="bob")
        self.assertTrue(del_success)

        # Search after deletion
        results = multi_user.search_user_db(discord_id=1002)
        self.assertEqual(len(results), 0)


class TestNativeMultiUser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import discord
        from discord.ext import commands
        TestMultiUserDatabase.setUp(self)
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        self.sync_patch = patch.object(self.bot.tree, 'sync', new_callable=AsyncMock, return_value=[])
        self.sync = self.sync_patch.start()
        self.addCleanup(self.sync_patch.stop)
        await multi_user.setup(self.bot)
        self.cog = self.bot.get_cog('MultiUser')
        self.interaction = SimpleNamespace(
            client=self.bot, user=SimpleNamespace(id=1001, name='listener'), guild=None,
            response=SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        self.environment = patch.dict(os.environ, {'bookshelfToken': 'previous-synthetic-credential'})
        self.environment.start()

    async def asyncTearDown(self):
        self.environment.stop()
        await self.bot.close()
        TestMultiUserDatabase.tearDown(self)

    async def open_modal(self):
        await self.cog.user_login.callback(self.cog, self.interaction)
        modal = self.interaction.response.send_modal.await_args.args[0]
        # Simulate Discord's TextInput refresh after modal submission.
        modal.username._value = 'listener'
        modal.password._value = 'synthetic-password'
        return modal

    async def test_native_registration(self):
        import discord
        from discord import app_commands
        self.assertIsInstance(self.cog, multi_user.commands.Cog)
        self.assertEqual({command.name for command in self.bot.tree.get_commands()},
                         {'login', 'select', 'remove-user', 'user'})
        self.assertIsInstance(self.cog.user_login, app_commands.Command)
        self.assertTrue(self.cog.user_check.guild_only)
        modal = await self.open_modal()
        self.assertIsInstance(modal, discord.ui.Modal)
        self.assertIsInstance(modal.username, discord.ui.TextInput)
        self.interaction.response.defer.assert_not_awaited()

    async def repeat_login(self):
        stored_token = 'stored-synthetic-secret'
        multi_user.insert_data(user='listener', token=stored_token, discord_id=1001)
        modal = await self.open_modal()
        stdout = io.StringIO()
        from unittest.mock import PropertyMock
        with patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                'token': 'fresh-synthetic-token', 'username': 'listener', 'type': 'user'}), \
             patch.object(type(self.bot), 'extensions', new_callable=PropertyMock,
                          return_value={'administration': object()}), \
             patch.object(self.bot, 'unload_extension', new_callable=AsyncMock) as unload, \
             patch.object(self.bot, 'load_extension', new_callable=AsyncMock) as load, \
             contextlib.redirect_stdout(stdout):
            await modal.on_submit(self.interaction)
            selected = os.environ.get('bookshelfToken')
        return stored_token, selected, stdout.getvalue(), unload, load

    async def test_repeat_login_selects_the_stored_row_credential(self):
        stored, selected, _, unload, load = await self.repeat_login()
        self.assertEqual(selected, stored)
        self.interaction.followup.send.assert_any_await(content='Successfully logged in as listener.', ephemeral=True)
        unload.assert_awaited_once_with('administration')
        load.assert_not_awaited()
        self.interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.interaction.response.send_message.assert_not_awaited()

    async def test_repeat_login_does_not_print_the_stored_token(self):
        stored, _, stdout, _, _ = await self.repeat_login()
        self.assertNotIn(stored, stdout)
        self.assertNotIn('synthetic-password', stdout)

    async def test_new_login_inserts_on_owning_sqlite_thread(self):
        modal = await self.open_modal()
        with patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                'token': 'new-synthetic-token', 'username': 'listener', 'type': 'user'}):
            await modal.on_submit(self.interaction)
        self.assertEqual(multi_user.search_user_db(1001, 'listener'), ('new-synthetic-token',))
        self.assertEqual(os.environ['bookshelfToken'], 'new-synthetic-token')

    async def test_invalid_login_leaves_account_and_database_unchanged(self):
        modal = await self.open_modal()
        with patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                'token': '', 'username': '', 'type': None}):
            await modal.on_submit(self.interaction)
        self.assertEqual(multi_user.search_user_db(), [])
        self.assertEqual(os.environ['bookshelfToken'], 'previous-synthetic-credential')
        self.interaction.followup.send.assert_awaited_once_with(
            'Login attempt failed! Please try again.', ephemeral=True)

    async def test_playback_refuses_login_and_selection_without_authorization(self):
        self.interaction.guild = SimpleNamespace(voice_client=object())
        with patch.object(multi_user.c, 'bookshelf_user_login') as login:
            await self.cog.user_login.callback(self.cog, self.interaction)
            await self.cog.user_select_db.callback(self.cog, self.interaction, 'listener')
        login.assert_not_called()
        self.interaction.response.send_modal.assert_not_awaited()
        self.interaction.response.defer.assert_not_awaited()
        self.assertEqual(self.interaction.response.send_message.await_count, 2)

    async def test_modal_rechecks_playback_before_login(self):
        modal = await self.open_modal()
        self.interaction.guild = SimpleNamespace(voice_client=object())
        with patch.object(multi_user.c, 'bookshelf_user_login') as login:
            await modal.on_submit(self.interaction)
        login.assert_not_called()
        self.interaction.response.send_message.assert_awaited_once_with(
            multi_user.PLAYBACK_MESSAGE, ephemeral=True)

    async def test_select_uses_stored_token_without_stdout_leak(self):
        multi_user.insert_data('listener', 'stored-synthetic-secret', 2002)
        stdout = io.StringIO()
        with patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                'token': 'refreshed-token', 'username': 'listener', 'type': 'user'}) as login, \
             contextlib.redirect_stdout(stdout):
            await self.cog.user_select_db.callback(self.cog, self.interaction, 'listener')
        login.assert_called_once_with(token='stored-synthetic-secret')
        self.assertEqual(os.environ['bookshelfToken'], 'stored-synthetic-secret')
        self.assertEqual(stdout.getvalue(), '')

    async def test_autocomplete_returns_native_filtered_choices(self):
        from discord import app_commands
        multi_user.insert_data('listener', 'synthetic-a', 1001)
        multi_user.insert_data('other', 'synthetic-b', 2002)
        with patch.object(multi_user.ownership_check.__globals__['settings'], 'OWNER_ONLY', False):
            choices = await self.cog.user_search_autocomplete(self.interaction, 'LIST')
        self.assertEqual([(choice.name, choice.value) for choice in choices], [('listener', 'listener')])
        self.assertTrue(all(isinstance(choice, app_commands.Choice) for choice in choices))

    async def test_owner_denial_uses_native_client_and_modal_owner(self):
        import utils
        with patch.object(utils.settings, 'OWNER_ONLY', True), \
             patch.object(self.bot, 'is_owner', new_callable=AsyncMock, return_value=False) as owner:
            for command in (self.cog.user_login, self.cog.user_select_db):
                self.assertFalse(await command.checks[0](self.interaction))
            modal = multi_user.UserLoginModal(self.cog, self.interaction.user.id)
            self.assertFalse(await modal.interaction_check(self.interaction))
            self.assertEqual(await self.cog.selected_user_autocomplete(self.interaction, ''), [])
        owner.assert_awaited()
        self.interaction.response.send_message.assert_awaited_once()

    async def test_remove_and_current_user_use_initial_response(self):
        multi_user.insert_data('listener', 'previous-synthetic-credential', 1001)
        await self.cog.user_check.callback(self.cog, self.interaction)
        self.interaction.response.send_message.assert_awaited_with(
            content='user **listener** is currently logged in.', ephemeral=True)
        await self.cog.remove_db_user.callback(self.cog, self.interaction, 'listener')
        self.assertEqual(multi_user.search_user_db(), [])
        self.interaction.response.defer.assert_not_awaited()


    async def test_admin_login_awaits_native_extension_loading(self):
        modal = await self.open_modal()
        with patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                'token': 'admin-synthetic-token', 'username': 'listener', 'type': 'admin'}), \
             patch.object(self.bot, 'load_extension', new_callable=AsyncMock) as load:
            await modal.on_submit(self.interaction)
        load.assert_awaited_once_with('administration')
        self.assertEqual(self.interaction.followup.send.await_count, 2)
        self.sync.assert_awaited_once_with()

    async def test_already_selected_login_does_not_reload_extensions(self):
        multi_user.insert_data('listener', 'previous-synthetic-credential', 1001)
        modal = await self.open_modal()
        with patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                'token': 'fresh-token', 'username': 'listener', 'type': 'user'}), \
             patch.object(self.bot, 'load_extension', new_callable=AsyncMock) as load, \
             patch.object(self.bot, 'unload_extension', new_callable=AsyncMock) as unload:
            await modal.on_submit(self.interaction)
        load.assert_not_awaited()
        unload.assert_not_awaited()
        self.sync.assert_not_awaited()
        self.interaction.followup.send.assert_awaited_once_with(
            content='login already registered, registration tied to abs user: listener', ephemeral=True)

    async def test_playback_start_during_authorization_prevents_account_change(self):
        modal = await self.open_modal()

        def authorize(*args, **kwargs):
            self.interaction.guild = SimpleNamespace(voice_client=object())
            return {'token': 'synthetic-token', 'username': 'listener', 'type': 'user'}

        with patch.object(multi_user.c, 'bookshelf_user_login', side_effect=authorize):
            await modal.on_submit(self.interaction)
        self.assertEqual(multi_user.search_user_db(), [])
        self.assertEqual(os.environ['bookshelfToken'], 'previous-synthetic-credential')
        self.interaction.followup.send.assert_awaited_once_with(multi_user.PLAYBACK_MESSAGE, ephemeral=True)

    async def test_selection_rejects_invalid_authorization(self):
        multi_user.insert_data('listener', 'stored-synthetic-secret', 1001)
        with patch.object(multi_user.c, 'bookshelf_user_login', return_value={
                'token': '', 'username': '', 'type': None}):
            await self.cog.user_select_db.callback(self.cog, self.interaction, 'listener')
        self.assertEqual(os.environ['bookshelfToken'], 'previous-synthetic-credential')
        self.interaction.followup.send.assert_awaited_once_with(
            'Error occured, please try again later.', ephemeral=True)

    async def test_autocomplete_caps_native_choices_at_twenty_five(self):
        import utils
        for index in range(30):
            multi_user.insert_data(f'listener-{index}', f'synthetic-{index}', 1001)
        with patch.object(utils.settings, 'OWNER_ONLY', False):
            choices = await self.cog.user_search_autocomplete(self.interaction, '')
        self.assertEqual(len(choices), 25)

    async def test_remove_autocomplete_preserves_its_existing_access(self):
        import utils
        multi_user.insert_data('listener', 'synthetic-credential', 1001)
        with patch.object(utils.settings, 'OWNER_ONLY', True), \
             patch.object(self.bot, 'is_owner', new_callable=AsyncMock, return_value=False):
            self.assertEqual(await self.cog.selected_user_autocomplete(self.interaction, ''), [])
            choices = await self.cog.user_search_autocomplete(self.interaction, '')
        self.assertEqual([(choice.name, choice.value) for choice in choices], [('listener', 'listener')])

    async def test_modal_rejects_a_different_discord_user(self):
        modal = multi_user.UserLoginModal(self.cog, 9999)
        self.assertFalse(await modal.interaction_check(self.interaction))
        self.interaction.response.send_message.assert_awaited_once_with(
            "You don't have permission to log in.", ephemeral=True)


if __name__ == "__main__":
    unittest.main()
