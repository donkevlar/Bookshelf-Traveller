"""Native owner identity and existing playback permission decisions, without a gateway."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
import settings
import utils


class TestPermissions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none(), owner_ids={10, 11})
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.close)
        self.user = SimpleNamespace(id=20, name='listener', roles=[])
        self.ctx = SimpleNamespace(client=self.bot, user=self.user,
                                   response=SimpleNamespace(send_message=AsyncMock()))

    async def test_owner_only_uses_all_configured_owners(self):
        with patch.object(settings, 'OWNER_ONLY', True):
            for user_id, expected in [(10, True), (11, True), (20, False)]:
                with self.subTest(user_id=user_id):
                    self.user.id = user_id
                    self.assertEqual(await utils.is_bot_owner(self.ctx), expected)
                    self.assertEqual(await utils.ownership_check(self.ctx), expected)
        with patch.object(settings, 'OWNER_ONLY', False):
            self.user.id = 20
            self.assertTrue(await utils.ownership_check(self.ctx))
            self.assertFalse(await utils.is_bot_owner(self.ctx))

    async def test_playback_role_does_not_grant_root_access(self):
        with patch.object(settings, 'PLAYBACK_ROLE', '30'):
            self.assertFalse(await utils.is_playback_manager(self.ctx))
            self.user.roles = [SimpleNamespace(id=30)]
            self.assertTrue(await utils.is_playback_manager(self.ctx))
            self.assertFalse(await utils.is_bot_owner(self.ctx))
            self.user.roles = [SimpleNamespace(id=31)]
            self.assertFalse(await utils.is_playback_manager(self.ctx))

    async def test_session_owner_and_new_playback_access_are_distinct(self):
        session = SimpleNamespace(sessionOwner='listener', activeSessions=1)
        with patch.object(settings, 'PLAYBACK_ROLE', ''), patch.object(settings, 'OWNER_ONLY', False):
            self.assertTrue(await utils.can_control_session(self.ctx, session, 'control'))
            self.assertTrue(await utils.can_control_session(self.ctx, session, 'announce'))
            self.assertFalse(await utils.can_control_session(self.ctx, session, 'start'))
            self.user.name = 'unrelated'
            self.assertFalse(await utils.can_control_session(self.ctx, session, 'control'))
            self.assertFalse(await utils.can_control_session(self.ctx, session, 'announce'))
            session.activeSessions = 0
            self.assertTrue(await utils.can_control_session(self.ctx, session, 'start'))
            with patch.object(settings, 'OWNER_ONLY', True):
                self.assertFalse(await utils.can_control_session(self.ctx, session, 'start'))

    async def test_denied_callback_has_no_playback_effect(self):
        effect = AsyncMock()

        @utils.check_session_control('control')
        async def callback(session, ctx):
            await effect()

        session = SimpleNamespace(sessionOwner='someone-else', activeSessions=1)
        with patch.object(settings, 'PLAYBACK_ROLE', ''):
            await callback(session, self.ctx)
        effect.assert_not_awaited()
        self.ctx.response.send_message.assert_awaited_once_with(
            "You don't have permission to control this session.", ephemeral=True)
        self.ctx.response.send_message.reset_mock()
        session.sessionOwner = self.user.name
        with patch.object(settings, 'PLAYBACK_ROLE', ''):
            await callback(session, self.ctx)
        effect.assert_awaited_once_with()
        self.ctx.response.send_message.assert_not_awaited()

    async def test_extension_lookup_returns_the_registered_instance(self):
        class Example(commands.Cog):
            pass
        instance = Example()
        await self.bot.add_cog(instance)
        self.assertIs(utils.get_extension_instance(self.bot, 'Example'), instance)
        self.assertIsNone(utils.get_extension_instance(self.bot, 'Absent'))


if __name__ == '__main__':
    unittest.main()
