"""Actual playback entry points with the existing owner/role/session policy."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
from test_audio_import import import_audio


class TestPlaybackPermissions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.audio = import_audio()
        from default_commands import PrimaryCommands
        from voice_adapter import VoiceAdapter
        import settings
        self.settings = settings
        self.bot = SimpleNamespace(is_ready=True, owner=SimpleNamespace(id=10), owners=[],
                                   voice_adapter=Mock(spec=VoiceAdapter), ext={})
        self.extension = object.__new__(self.audio.AudioPlayBack)
        self.audio.AudioPlayBack.__init__(self.extension, self.bot)
        self.extension.bot = self.bot
        self.bot.ext['AudioPlayBack'] = self.extension
        self.discovery = object.__new__(PrimaryCommands)
        self.discovery.bot = self.bot

    def context(self, user_id, username='listener', role=False):
        actor = SimpleNamespace(id=user_id, username=username,
                                roles=[SimpleNamespace(id=30)] if role else [],
                                voice=SimpleNamespace(channel=SimpleNamespace(id=100)))
        return SimpleNamespace(bot=self.bot, user=actor, author=actor,
                               send=AsyncMock(), defer=AsyncMock(),
                               message=SimpleNamespace(embeds=[SimpleNamespace(
                                   url='https://fixture.invalid/items/book', title='Fixture Book')]))

    async def test_all_start_paths_keep_the_existing_role_policy(self):
        # Authorized cases reach normal metadata validation and stop there;
        # no audio is decoded or played in this authorization test.
        cases = [(True, 10, False, 0, True), (True, 20, True, 0, True),
                 (True, 20, False, 0, False), (False, 20, False, 0, True),
                 (False, 20, False, 1, False), (True, 20, False, 1, False)]
        for owner_only, user_id, role, active, permitted in cases:
            for entry in ['shared', 'slash', 'discover']:
                with self.subTest(owner_only=owner_only, user_id=user_id, role=role,
                                  active=active, entry=entry):
                    ctx = self.context(user_id, role=role)
                    self.extension.activeSessions = active
                    with patch.object(self.settings, 'OWNER_ONLY', owner_only), \
                         patch.object(self.settings, 'PLAYBACK_ROLE', '30'), \
                         patch.object(self.audio.c, 'bookshelf_get_item_details',
                                      AsyncMock(return_value={'mediaType': 'book'})) as details, \
                         patch.object(self.audio.c, 'bookshelf_get_current_chapter',
                                      AsyncMock(return_value=(None, [], False, False))):
                        if entry == 'shared':
                            await self.extension._play_audio_core(ctx, 'book')
                        elif entry == 'slash':
                            await self.audio.AudioPlayBack.play_audio.callback(self.extension, ctx, 'book')
                        else:
                            await self.discovery.callback_interaction_discover(ctx)
                    if permitted:
                        details.assert_awaited_once_with('book')
                        ctx.defer.assert_awaited_once_with(ephemeral=True)
                    else:
                        details.assert_not_awaited()
                        ctx.defer.assert_not_awaited()
                        ctx.send.assert_awaited_once()

    async def test_autoplay_entry_points_keep_session_and_role_control(self):
        cases = [(10, False, 'other', True), (20, True, 'other', True),
                 (20, False, 'listener', True), (20, False, 'other', False)]
        for owner_only in [True, False]:
            for user_id, role, session_owner, permitted in cases:
                for entry in ['series-slash', 'series-button', 'podcast-button']:
                    with self.subTest(owner_only=owner_only, user_id=user_id, role=role,
                                      session_owner=session_owner, entry=entry):
                        self.extension.sessionOwner = session_owner
                        self.extension.seriesAutoplay = True
                        self.extension.podcastAutoplay = True
                        self.extension.voice_state = object()
                        self.extension.play_state = 'playing'
                        self.extension.isPodcast = False
                        self.extension.currentSeries = {'name': 'Fixture Series'}
                        self.extension.seriesList = ['book']
                        ctx = self.context(user_id, role=role)
                        with patch.object(self.settings, 'OWNER_ONLY', owner_only), \
                             patch.object(self.settings, 'PLAYBACK_ROLE', '30'), \
                             patch.object(self.extension, 'update_callback_embed', AsyncMock()) as update:
                            if entry == 'series-slash':
                                await self.audio.AudioPlayBack.toggle_series_autoplay.callback(self.extension, ctx)
                            elif entry == 'series-button':
                                await self.audio.AudioPlayBack.callback_toggle_series_auto_button.callback(self.extension, ctx)
                            else:
                                await self.audio.AudioPlayBack.callback_toggle_podcast_auto_button.callback(self.extension, ctx)
                        value = self.extension.podcastAutoplay if entry == 'podcast-button' else self.extension.seriesAutoplay
                        self.assertEqual(value, not permitted)
                        if not permitted:
                            update.assert_not_awaited()
                            ctx.send.assert_awaited_once()
                        elif entry != 'series-slash':
                            update.assert_awaited_once()

    async def test_playback_role_does_not_make_a_user_a_bot_owner(self):
        import utils
        ctx = self.context(20, role=True)
        with patch.object(self.settings, 'PLAYBACK_ROLE', '30'):
            self.assertTrue(await utils.is_playback_manager(ctx))
            self.assertFalse(await utils.is_bot_owner(ctx))


if __name__ == '__main__':
    unittest.main()
