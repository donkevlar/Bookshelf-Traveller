"""Exercise the native discord.py context-menu lifecycle without a gateway."""
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import discord
from discord import app_commands
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))


class TestContextMenus(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.close)
        await self.bot.load_extension('context-menus')

    def menu(self):
        return self.bot.tree.get_command('Repeat', type=discord.AppCommandType.message)

    async def test_repeat_uses_the_selected_message(self):
        menu = self.menu()
        self.assertIsInstance(menu, app_commands.ContextMenu)
        interaction = Mock(spec=discord.Interaction)
        interaction.response = Mock()
        interaction.response.send_message = AsyncMock()
        message = Mock(spec=discord.Message)
        message.content = 'Selected message content'
        await menu.callback(interaction, message)
        interaction.response.send_message.assert_awaited_once_with(message.content)

    async def test_unload_removes_the_menu(self):
        self.assertIsNotNone(self.menu())
        await self.bot.unload_extension('context-menus')
        self.assertIsNone(self.menu())

    async def test_reload_replaces_the_callback_without_duplicates(self):
        before = self.menu()
        await self.bot.reload_extension('context-menus')
        after = self.menu()
        self.assertIsNot(before, after)
        self.assertIsNot(before.callback.__self__, after.callback.__self__)
        self.assertEqual(self.bot.tree.get_commands(type=discord.AppCommandType.message), [after])


if __name__ == '__main__':
    unittest.main()
