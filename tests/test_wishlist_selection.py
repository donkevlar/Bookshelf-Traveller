"""Wishlist buttons update the selected owner's actual SQLite rows."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
import wishlist


class TestWishlistSelection(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.database = wishlist.SQLiteDatabase(str(Path(self.directory.name) / 'wishlist.db'))
        await self.database.connect()
        await self.database.create_wishlist_table()
        self.database_patch = patch.object(wishlist, 'db', self.database)
        self.database_patch.start()
        self.owner = SimpleNamespace(id=10)
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none(), owner_ids={10})
        await self.bot.__aenter__()
        self.extension = wishlist.WishList(self.bot)
        self.extension.wishlist_view_embed = AsyncMock(return_value=[discord.Embed(title='Shared title')])
        for user_id in [10, 20, 30]:
            await self.database.insert_wishlist_data(
                'Shared title', f'Author {user_id}', 'Description', '',
                'fixture', str(user_id), user_id, '{}')

    async def asyncTearDown(self):
        self.database_patch.stop()
        await self.database.close()
        await self.bot.close()
        self.directory.cleanup()

    def context(self, user_id):
        actor = self.owner if user_id == 10 else SimpleNamespace(id=user_id, roles=[SimpleNamespace(id=99)])
        return SimpleNamespace(user=actor, client=self.bot,
                               response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                               followup=SimpleNamespace(send=AsyncMock()))

    async def view(self, actor_id, selected=0):
        context = self.context(actor_id)
        views = []
        async def send(view, interaction, *, ephemeral=False):
            self.assertTrue(ephemeral)
            self.assertIsInstance(view, wishlist.PaginationView)
            views.append(view)
            self.addCleanup(view.stop)
        with patch.object(wishlist.PaginationView, 'send', send):
            await wishlist.WishList.view_wishlist.callback(self.extension, context, user=str(selected))
        return context, views[0] if views else None, views

    async def pending(self, user_id):
        return len(await self.database.search_wishlist_db(discord_id=user_id))

    async def test_owner_removes_from_selected_users_list(self):
        context, paginator, _ = await self.view(10, 20)
        await paginator.action(context, paginator.pages[0])
        self.assertEqual(await self.pending(20), 0)
        self.assertEqual(await self.pending(10), 1)
        self.assertEqual(await self.pending(30), 1)

    async def test_ordinary_user_removes_from_own_list(self):
        context, paginator, _ = await self.view(20)
        await paginator.action(context, paginator.pages[0])
        self.assertEqual(await self.pending(20), 0)
        self.assertEqual(await self.pending(10), 1)

    async def test_role_does_not_grant_another_users_wishlist(self):
        context, paginator, views = await self.view(20, 30)
        self.assertIsNone(paginator)
        self.assertEqual(views, [])
        context.response.send_message.assert_awaited_once_with('Permission Denied!', ephemeral=True)
        self.assertEqual(await self.pending(30), 1)

    async def test_concurrent_views_keep_their_selected_owner(self):
        first_context, first, _ = await self.view(10, 20)
        second_context, second, _ = await self.view(10, 30)
        await first.action(first_context, first.pages[0])
        self.assertEqual(await self.pending(20), 0)
        self.assertEqual(await self.pending(30), 1)
        await second.action(second_context, second.pages[0])
        self.assertEqual(await self.pending(30), 0)
        self.assertEqual(await self.pending(10), 1)

    async def test_foreign_role_cannot_invoke_selected_list_removal(self):
        _, paginator, _ = await self.view(10, 30)
        foreign = self.context(20)
        await paginator.action(foreign, paginator.pages[0])
        foreign.response.send_message.assert_awaited_once_with('Permission Denied!', ephemeral=True)
        self.assertEqual(await self.pending(30), 1)


if __name__ == '__main__':
    unittest.main()
