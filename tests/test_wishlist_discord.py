"""Native wishlist commands and per-message request controls; no network access."""
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord import app_commands
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
import wishlist


class TestWishlistDiscord(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        global wishlist
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none(), owner_ids={10})
        await self.bot.__aenter__()
        self.directory = tempfile.TemporaryDirectory()
        self.previous_directory = Path.cwd()
        os.chdir(self.directory.name)
        await self.bot.load_extension('wishlist')
        wishlist = importlib.import_module('wishlist')
        self.database = wishlist.db
        self.cog = self.bot.get_cog('WishList')
        self.book = {'title': 'A book', 'author': 'Writer', 'id': 'open-id',
                     'asin': 'audible-id', 'cover': 'https://example.invalid/cover',
                     'publishedYear': '2020', 'description': 'Text'}

    async def asyncTearDown(self):
        await self.bot.unload_extension('wishlist')
        await self.bot.close()
        os.chdir(self.previous_directory)
        self.directory.cleanup()

    def interaction(self, user_id=20):
        return SimpleNamespace(
            client=self.bot, user=SimpleNamespace(id=user_id, name='reader', roles=[]),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(), delete_original_response=AsyncMock())

    async def test_native_registration_and_database_lifecycle(self):
        self.assertEqual({command.name for command in self.bot.tree.get_commands()},
                         {'add-book', 'remove-book', 'wishlist', 'view-all-wishlists'})
        self.assertTrue(all(isinstance(command, app_commands.Command)
                            for command in self.bot.tree.get_commands()))
        self.assertEqual(await self.database.search_all_wishlists(), [])
        for name, option in [('add-book', 'provider'), ('remove-book', 'book'), ('wishlist', 'user')]:
            parameter = next(p for p in self.bot.tree.get_command(name).parameters if p.name == option)
            self.assertTrue(parameter.autocomplete)
        await self.bot.unload_extension('wishlist')
        self.assertEqual(self.bot.tree.get_commands(), [])
        with self.assertRaises(ValueError):
            await self.database.conn.execute('SELECT 1')
        await self.bot.load_extension('wishlist')

    async def test_select_request_uses_native_controls_and_selected_provider(self):
        view = wishlist.WishlistRequestView(self.bot, 20, [self.book], 'audible.ca')
        self.assertIsInstance(view, discord.ui.View)
        self.assertIsInstance(view.selection, discord.ui.Select)
        view.selection._values = ['0']
        interaction = self.interaction()
        await view.on_search_menu_select(interaction)
        self.assertFalse(view.request.disabled)
        self.assertIsInstance(interaction.response.edit_message.call_args.kwargs['embed'], discord.Embed)
        with patch.object(wishlist.c, 'bookshelf_title_search', AsyncMock(return_value=[])):
            await view.request_button_callback(interaction)
            duplicate = self.interaction()
            await view.request_button_callback(duplicate)
            duplicate.response.send_message.assert_awaited_once()
        rows = await self.database.search_wishlist_db(20)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][4:7], ('audible.ca', 'audible-id', 20))
        self.assertEqual(json.loads(rows[0][7]), self.book)
        self.assertTrue(all(item.disabled for item in view.children))

    async def test_foreign_user_cannot_select_request_or_cancel(self):
        view = wishlist.WishlistRequestView(self.bot, 20, [self.book], 'google')
        view.selection._values = ['0']
        interaction = self.interaction(30)
        await view.on_search_menu_select(interaction)
        await view.request_button_callback(interaction)
        await view.cancel_button_callback(interaction)
        self.assertIsNone(view.selected_book)
        self.assertFalse(view.finished)
        interaction.delete_original_response.assert_not_awaited()
        self.assertEqual(await self.database.search_all_wishlists(), [])
        view.stop()

    async def test_force_and_search_state_are_per_view(self):
        first = wishlist.WishlistRequestView(self.bot, 20, [self.book], 'google', force=True)
        second = wishlist.WishlistRequestView(self.bot, 30, [self.book], 'google')
        first.selected_book = self.book
        second.selected_book = self.book
        with patch.object(wishlist.c, 'bookshelf_title_search', AsyncMock(return_value=[self.book])) as search:
            await first.request_button_callback(self.interaction(20))
            search.assert_not_awaited()
            await second.request_button_callback(self.interaction(30))
            search.assert_awaited_once_with('A book')
        self.assertEqual(len(await self.database.search_wishlist_db(20)), 1)
        self.assertEqual(len(await self.database.search_wishlist_db(30)), 0)

    async def test_cancel_deletes_only_request_message(self):
        view = wishlist.WishlistRequestView(self.bot, 20, [self.book], 'google')
        interaction = self.interaction()
        await view.cancel_button_callback(interaction)
        interaction.delete_original_response.assert_awaited_once()
        self.assertTrue(view.is_finished())

    async def test_add_search_deduplicates_and_caps_options(self):
        books = [dict(self.book, title=f'Book {index}') for index in range(30)]
        interaction = self.interaction()
        with patch.object(wishlist.c, 'bookshelf_search_books', AsyncMock(return_value=books + books)):
            await self.cog.add_book_command.callback(self.cog, interaction, 'Book', False, 'google')
        view = interaction.followup.send.call_args.kwargs['view']
        self.assertEqual(len(view.selection.options), 25)
        self.assertEqual(view.author_id, 20)
        self.assertTrue(interaction.followup.send.call_args.kwargs['ephemeral'])
        view.stop()

    async def test_owner_only_all_lists_and_user_autocomplete(self):
        interaction = self.interaction(20)
        self.assertFalse(await self.cog.view_all_wishlists.checks[0](interaction))
        self.assertEqual(await self.cog.user_wishlist_auto(interaction, ''), [])
        self.assertTrue(await self.cog.view_all_wishlists.checks[0](self.interaction(10)))

    async def test_provider_autocomplete_returns_native_choices(self):
        choices = await self.cog.add_book_provider_auto(self.interaction(), 'audible.')
        self.assertTrue(choices)
        self.assertTrue(all(isinstance(choice, app_commands.Choice) for choice in choices))
        self.assertTrue(all('audible.' in choice.value for choice in choices))

    async def test_all_lists_uses_shared_native_paginator(self):
        pages = [discord.Embed(title='A book')]
        sent = []
        async def send(view, interaction, *, ephemeral=False):
            sent.append(view)
            self.assertTrue(ephemeral)
        with patch.object(self.cog, 'wishlist_view_embed', AsyncMock(return_value=pages)) as read:
            with patch.object(wishlist.PaginationView, 'send', send):
                await self.cog.view_all_wishlists.callback(self.cog, self.interaction(10))
        read.assert_awaited_once_with(10, search_all=True)
        self.assertIsInstance(sent[0], wishlist.PaginationView)
        self.assertEqual(sent[0].pages, pages)
        sent[0].stop()

    async def test_remove_command_and_autocomplete_keep_own_sql_scope(self):
        for user_id in [20, 30]:
            await self.database.insert_wishlist_data(
                'A book', f'Author {user_id}', '', '', 'google', 'id', user_id,
                json.dumps(self.book))
        choices = await self.cog.book_search_autocomplete(self.interaction(20), 'a BOOK')
        self.assertEqual([(choice.name, choice.value) for choice in choices], [('A book', 'A book')])
        await self.cog.remove_book_command.callback(self.cog, self.interaction(20), 'A book')
        self.assertEqual(await self.database.search_wishlist_db(20), [])
        self.assertEqual(len(await self.database.search_wishlist_db(30)), 1)

    async def test_owner_user_autocomplete_deduplicates_sql_owners(self):
        for title in ['First', 'Second']:
            await self.database.insert_wishlist_data(title, 'Writer', '', '', 'google', title, 20, '{}')
        user = SimpleNamespace(id=20, display_name='Reader')
        with patch.object(self.bot, 'fetch_user', AsyncMock(return_value=user)) as fetch:
            choices = await self.cog.user_wishlist_auto(self.interaction(10), 'READ')
        fetch.assert_awaited_once_with(20)
        self.assertEqual([(choice.name, choice.value) for choice in choices], [('Reader', '20')])

    async def test_owner_nudge_uses_application_owner(self):
        owner = SimpleNamespace(send=AsyncMock())
        view = wishlist.WishlistRequestView(self.bot, 20, [self.book], 'google', force=True, nudge=True)
        view.selected_book = self.book
        with patch.object(self.bot, 'application_info', AsyncMock(return_value=SimpleNamespace(owner=owner))):
            await view.request_button_callback(self.interaction())
        owner.send.assert_awaited_once()
        self.assertIsInstance(owner.send.call_args.kwargs['embed'], discord.Embed)


if __name__ == '__main__':
    unittest.main()
