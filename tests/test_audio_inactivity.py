import asyncio
import unittest
from datetime import datetime
from functools import partial

from interactions import IntervalTrigger, Task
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
        self.extension.session_update = SimpleNamespace(running=False, stop=Mock())
        self.extension.auto_kill_session = SimpleNamespace(running=True, stop=Mock())
        self.close_session = AsyncMock()
        self.patch_close = patch.object(self.audio.c, 'bookshelf_close_session', self.close_session)
        self.patch_close.start()
        self.addCleanup(self.patch_close.stop)

    async def run_timeout(self, during_wait=None):
        async def grace_period(seconds):
            self.assertEqual(seconds, 60)
            if during_wait:
                during_wait()
        with patch.object(self.audio.asyncio, 'sleep', side_effect=grace_period):
            await self.audio.AudioPlayBack.auto_kill_session.callback(self.extension)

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
        self.extension.auto_kill_session = SimpleNamespace(running=True, stop=Mock())
        self.extension.session_update = SimpleNamespace(running=True, stop=Mock())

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
        self.extension.announcement_message = SimpleNamespace(edit=AsyncMock(side_effect=replace))
        await self.run_timeout()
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
        timer = Task(partial(self.audio.AudioPlayBack.auto_kill_session.callback, extension),
                     IntervalTrigger(hours=1))
        extension.auto_kill_session = timer
        extension.session_update.start = Mock()
        extension.update_callback_embed = AsyncMock()
        self.voice.pause = Mock()
        self.voice.resume = Mock()
        entered = asyncio.Event()
        release = asyncio.Event()
        ctx = Mock()
        callbacks = self.audio.AudioPlayBack
        timer.on_error = Mock()
        fired = None
        schedulers = []

        async def resume_and_pause():
            await callbacks.callback_play_button.callback(extension, ctx)
            await callbacks.callback_pause_button.callback(extension, ctx)
            schedulers.append(timer.task)

        async def grace(seconds):
            self.assertEqual(seconds, 60)
            entered.set()
            await release.wait()

        async def edit(**kwargs):
            if during_edit:
                await resume_and_pause()

        self.warning.edit.side_effect = edit
        try:
            with patch.object(self.audio, 'can_control_session', AsyncMock(return_value=True)), \
                 patch.object(timer, 'start', wraps=timer.start) as start, \
                 patch.object(self.audio.asyncio, 'sleep', side_effect=grace):
                await callbacks.callback_pause_button.callback(extension, ctx)
                schedulers.append(timer.task)
                # Use the real SDK's dispatch and exactly the arguments passed to its scheduler.
                fired = timer._fire(datetime.now(), *start.call_args.args)
                await asyncio.wait_for(entered.wait(), timeout=1)
                if not during_edit:
                    await resume_and_pause()
                    self.assertFalse(fired.done(), 'SDK stop must leave its fired callback alive')
                release.set()
                await asyncio.wait_for(fired, timeout=1)
                self.assertIsNot(schedulers[0], timer.task)
                self.assertTrue(timer.running)
                self.assertEqual(extension.play_state, 'paused')
                self.assertEqual(extension.sessionID, 'old-session')
                self.voice.stop.assert_not_called()
                self.voice.disconnect.assert_not_awaited()
                self.audio_source.cleanup.assert_not_called()
                self.close_session.assert_not_awaited()
                self.warning.delete.assert_awaited_once_with()
                timer.on_error.assert_not_called()
        finally:
            release.set()
            timer.stop()
            await asyncio.gather(*schedulers, *([fired] if fired else []), return_exceptions=True)

    async def test_resume_then_pause_during_grace_keeps_new_timer(self):
        await self.check_resume_then_pause_with_real_timer()

    async def test_resume_then_pause_during_warning_edit_keeps_new_timer(self):
        await self.check_resume_then_pause_with_real_timer(during_edit=True)


if __name__ == '__main__':
    unittest.main()
