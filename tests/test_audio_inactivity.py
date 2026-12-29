import asyncio
import unittest
import discord
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_audio_import import import_audio


class TestAudioInactivity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio = import_audio()
        self.warning = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        self.channel = SimpleNamespace(send=AsyncMock(return_value=self.warning))
        self.bot = SimpleNamespace(
            voice_adapter=Mock(),
            get_bot_voice_state=Mock(return_value=None),
            fetch_channel=AsyncMock(return_value=self.channel),
            change_presence=AsyncMock(),
        )
        self.extension = object.__new__(self.audio.AudioPlayBack)
        self.extension.bot = self.bot
        self.audio.AudioPlayBack.__init__(self.extension, self.bot)
        self.extension.client = self.bot
        self.extension.voice_state = SimpleNamespace(stop=Mock(), disconnect=AsyncMock())
        self.voice = self.extension.voice_state
        self.extension.audioObj = Mock()
        self.audio_source = self.extension.audioObj
        self.extension.sessionID = 'old-session'
        self.extension.play_state = 'paused'
        self.extension.audio_message = Mock()
        self.extension.announcement_message = None
        self.extension.activeSessions = 1
        self.extension.current_channel = 20
        self.extension.session_update = SimpleNamespace(is_running=Mock(return_value=False), stop=Mock())
        self.extension.auto_kill_session = SimpleNamespace(is_running=Mock(return_value=True), stop=Mock())
        self.close_session = AsyncMock()
        self.patch_close = patch.object(self.audio.c, 'bookshelf_close_session', self.close_session)
        self.patch_close.start()
        self.addCleanup(self.patch_close.stop)

    async def run_timeout(self, during_wait=None):
        async def grace_period(seconds):
            self.assertEqual(seconds, 60)
            if during_wait:
                during_wait()
        with patch.object(self.audio, 'asyncio', wraps=asyncio) as clock:
            clock.sleep = AsyncMock(side_effect=grace_period)
            await self.audio.AudioPlayBack.auto_kill_session.coro(self.extension)

    async def test_timeout_cleans_active_adapter_without_command_client_voice(self):
        await self.run_timeout()
        self.voice.stop.assert_called_once_with()
        self.voice.disconnect.assert_awaited_once_with()
        self.close_session.assert_awaited_once_with('old-session')
        self.audio_source.cleanup.assert_called_once_with()
        self.assertEqual(self.extension.play_state, 'stopped')
        self.assertEqual(self.extension.sessionID, '')
        self.assertEqual(self.extension.activeSessions, 0)
        self.assertIsNone(self.extension.voice_state)
        self.bot.get_bot_voice_state.assert_not_called()
        self.warning.edit.assert_awaited_once()
        self.warning.delete.assert_not_awaited()

    async def test_resumed_playback_is_retained(self):
        await self.run_timeout(lambda: setattr(self.extension, 'play_state', 'playing'))
        self.voice.stop.assert_not_called()
        self.close_session.assert_not_awaited()
        self.warning.delete.assert_awaited_once_with()
        self.assertEqual(self.extension.play_state, 'playing')

    async def test_replacement_session_is_retained(self):
        await self.run_timeout(lambda: setattr(self.extension, 'sessionID', 'new-session'))
        self.voice.stop.assert_not_called()
        self.close_session.assert_not_awaited()
        self.warning.delete.assert_awaited_once_with()
        self.extension.auto_kill_session.stop.assert_not_called()
        self.assertEqual(self.extension.sessionID, 'new-session')

    def replace_session(self):
        self.extension.sessionID = 'new-session'
        self.extension.play_state = 'paused'
        self.extension.audio_message = Mock()
        self.extension.voice_state = SimpleNamespace(stop=Mock(), disconnect=AsyncMock())
        self.extension.audioObj = Mock()
        self.extension.auto_kill_session = SimpleNamespace(is_running=Mock(return_value=True), stop=Mock())
        self.extension.session_update = SimpleNamespace(is_running=Mock(return_value=True), stop=Mock())

    def assert_replacement_retained(self):
        self.assertEqual(self.extension.sessionID, 'new-session')
        self.assertEqual(self.extension.play_state, 'paused')
        self.extension.voice_state.stop.assert_not_called()
        self.extension.voice_state.disconnect.assert_not_awaited()
        self.extension.audioObj.cleanup.assert_not_called()
        self.extension.auto_kill_session.stop.assert_not_called()
        self.extension.session_update.stop.assert_not_called()
        self.assertEqual(self.extension.activeSessions, 1)

    async def test_resume_during_warning_edit_is_retained(self):
        async def resume(**kwargs):
            self.extension.play_state = 'playing'
        self.warning.edit.side_effect = resume
        await self.run_timeout()
        self.voice.stop.assert_not_called()
        self.close_session.assert_not_awaited()
        self.assertEqual(self.extension.play_state, 'playing')
        self.warning.delete.assert_awaited_once_with()

    async def test_replacement_during_warning_edit_is_retained(self):
        async def replace(**kwargs):
            self.replace_session()
        self.warning.edit.side_effect = replace
        await self.run_timeout()
        self.assert_replacement_retained()
        self.close_session.assert_not_awaited()
        self.warning.delete.assert_awaited_once_with()

    async def test_replacement_during_warning_delete_keeps_its_timer(self):
        async def replace():
            self.replace_session()
        self.warning.delete.side_effect = replace
        await self.run_timeout(lambda: setattr(self.extension, 'play_state', 'playing'))
        self.assert_replacement_retained()

    async def test_replacement_during_cleanup_announcement_is_retained(self):
        async def replace(**kwargs):
            self.replace_session()
        attachment = discord.Attachment(data={
            'id': '1', 'filename': 'bookshelf-cover-image-book.png', 'size': 1,
            'url': 'https://cdn.invalid/cover', 'proxy_url': 'https://cdn.invalid/cover',
        }, state=SimpleNamespace(http=None))
        self.extension.bookItemID = 'book'
        self.extension.cover_image = 'https://old.invalid/?token=secret'
        announcement = SimpleNamespace(edit=AsyncMock(side_effect=replace), attachments=[attachment])
        self.extension.announcement_message = announcement
        await self.run_timeout()
        sent = announcement.edit.await_args.kwargs
        self.assertEqual(sent['embed'].image.url, 'attachment://' + attachment.filename)
        self.assertEqual(sent['attachments'], [attachment])
        self.assertNotIn('secret', str(sent['embed'].to_dict()))
        self.assert_replacement_retained()
        self.close_session.assert_not_awaited()

    async def test_replacement_during_voice_disconnect_is_retained(self):
        async def replace():
            self.replace_session()
        self.voice.disconnect.side_effect = replace
        await self.run_timeout()
        self.assert_replacement_retained()
        self.close_session.assert_not_awaited()

    async def test_replacement_during_abs_close_is_retained(self):
        async def replace(session_id):
            self.assertEqual(session_id, 'old-session')
            self.replace_session()
        self.close_session.side_effect = replace
        await self.run_timeout()
        self.assert_replacement_retained()

    async def test_replacement_during_presence_update_is_retained(self):
        async def replace(**kwargs):
            self.replace_session()
        self.bot.change_presence.side_effect = replace
        await self.run_timeout()
        self.assert_replacement_retained()

    async def test_new_voice_with_same_session_and_message_is_retained(self):
        replacement = SimpleNamespace(stop=Mock(), disconnect=AsyncMock())
        async def replace(**kwargs):
            self.extension.voice_state = replacement
        self.warning.edit.side_effect = replace
        await self.run_timeout()
        replacement.stop.assert_not_called()
        replacement.disconnect.assert_not_awaited()
        self.audio_source.cleanup.assert_not_called()
        self.close_session.assert_not_awaited()

    async def test_new_audio_with_same_session_and_message_is_retained(self):
        replacement = Mock()
        async def replace(**kwargs):
            self.extension.audioObj = replacement
        self.warning.edit.side_effect = replace
        await self.run_timeout()
        self.voice.stop.assert_not_called()
        replacement.cleanup.assert_not_called()
        self.close_session.assert_not_awaited()

    async def check_resume_then_pause_with_real_timer(self, during_edit=False):
        extension = self.extension
        # Remove only the external-effect stub: the Cog descriptor supplies
        # its real, instance-bound discord.ext.tasks.Loop and before_loop.
        del extension.auto_kill_session
        timer = extension.auto_kill_session
        timer.change_interval(seconds=0.001)
        extension.session_update.start = Mock()
        extension.update_callback_embed = AsyncMock()
        self.voice.pause = Mock()
        self.voice.resume = Mock()
        entered = asyncio.Event()
        release = asyncio.Event()
        edit_entered = asyncio.Event()
        edit_release = asyncio.Event()
        ctx = Mock(spec=discord.Interaction)
        ctx.response = SimpleNamespace(is_done=Mock(return_value=False), send_message=AsyncMock())
        ctx.followup = SimpleNamespace(send=AsyncMock())
        callbacks = self.audio.AudioPlayBack
        fixture_tasks = []

        async def resume_and_pause():
            await callbacks.callback_play_button(extension, ctx)
            await callbacks.callback_pause_button(extension, ctx)

        async def grace(seconds):
            if seconds == 60:
                entered.set()
                await release.wait()
            else:
                # Leave the SDK clock and the controller's relative initial
                # wait real; only the source's 60-second grace is held.
                await asyncio.sleep(seconds)

        async def edit(**kwargs):
            if during_edit:
                edit_entered.set()
                # The independent interaction below overlaps this suspended
                # edit. It is never a child awaited by the old notification.
                await edit_release.wait()

        self.warning.edit.side_effect = edit
        try:
            with patch.object(self.audio, 'can_control_session', AsyncMock(return_value=True)), \
                 patch.object(self.audio, 'asyncio', wraps=asyncio) as clock:
                clock.sleep = AsyncMock(side_effect=grace)
                # Exception matching needs the actual class, not a wrapped mock.
                clock.CancelledError = asyncio.CancelledError
                await callbacks.callback_pause_button(extension, ctx)
                first = timer.get_task()
                fixture_tasks.append(first)
                await asyncio.wait_for(entered.wait(), timeout=1)
                # The replacement pause uses the same native Loop but must
                # remain pending rather than immediately warn a second time.
                timer.change_interval(hours=1)
                if during_edit:
                    release.set()
                    await asyncio.wait_for(edit_entered.wait(), timeout=1)
                interaction = asyncio.create_task(resume_and_pause())
                fixture_tasks.append(interaction)
                await asyncio.wait_for(asyncio.shield(interaction), timeout=1)
                release.set()
                await asyncio.wait_for(
                    asyncio.gather(first, return_exceptions=True), timeout=1)
                self.assertTrue(first.cancelled(), 'the old timer must finish by cancellation')
                # restart schedules its new Loop after cancellation completes.
                await asyncio.sleep(0)
                replacement = timer.get_task()
                if replacement is not None and replacement not in fixture_tasks:
                    fixture_tasks.append(replacement)
                self.assertIsNot(first, replacement)
                self.assertTrue(timer.is_running())
                self.assertFalse(timer.failed())
                self.assertEqual(extension.play_state, 'paused')
                self.assertEqual(extension.sessionID, 'old-session')
                self.voice.stop.assert_not_called()
                self.voice.disconnect.assert_not_awaited()
                self.audio_source.cleanup.assert_not_called()
                self.close_session.assert_not_awaited()
                self.warning.delete.assert_awaited_once_with()
        finally:
            release.set()
            edit_release.set()
            # Cancel rather than stop: stop is graceful and an hour-long
            # before_loop must not survive the fixture, even after failure.
            for task in fixture_tasks:
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*[task for task in fixture_tasks if task is not None],
                                 return_exceptions=True)
            # A pending restart callback can have installed a new task while
            # the cancelled old task settled; collect that native task too.
            await asyncio.sleep(0)
            current = timer.get_task()
            timer.cancel()
            if current is not None:
                await asyncio.gather(current, return_exceptions=True)

    async def test_resume_then_pause_during_grace_keeps_new_timer(self):
        await self.check_resume_then_pause_with_real_timer()

    async def test_resume_then_pause_during_warning_edit_keeps_new_timer(self):
        await self.check_resume_then_pause_with_real_timer(during_edit=True)


if __name__ == '__main__':
    unittest.main()
