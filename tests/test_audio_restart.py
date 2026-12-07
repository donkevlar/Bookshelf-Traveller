import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from test_audio_import import import_audio


class TestAudioRestart(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio = import_audio()
        from voice_adapter import VoiceAdapter, VoiceStateShim

        self.adapter = Mock(spec=VoiceAdapter)
        self.extension = object.__new__(self.audio.AudioPlayBack)
        self.audio.AudioPlayBack.__init__(
            self.extension, SimpleNamespace(voice_adapter=self.adapter)
        )
        self.extension.voice_state = VoiceStateShim(self.adapter, 123, None)
        self.extension.needs_restart = True
        self.extension.audioObj = Mock()
        self.extension.restart_media_from_beginning = AsyncMock(return_value=True)
        self.extension.cleanup_session = AsyncMock()

    async def run_update(self):
        # Invoke the real task callback without starting its recurring timer.
        await self.audio.AudioPlayBack.session_update.callback(self.extension)

    async def test_restart_uses_voice_adapter_when_command_client_has_no_voice(self):
        self.extension.audio_context = SimpleNamespace(voice_state=None)
        await self.run_update()
        self.adapter.stop.assert_called_once_with(123)
        self.adapter.play.assert_called_once_with(123, self.extension.audioObj, on_end=None)
        self.extension.cleanup_session.assert_not_awaited()
        self.assertFalse(self.extension.needs_restart)

    async def test_restart_does_not_require_original_command_context(self):
        self.extension.audio_context = None
        await self.run_update()
        self.adapter.stop.assert_called_once_with(123)
        self.adapter.play.assert_called_once_with(123, self.extension.audioObj, on_end=None)
        self.extension.cleanup_session.assert_not_awaited()

    async def test_failed_restart_cleans_up_without_restarting_voice(self):
        self.extension.restart_media_from_beginning.return_value = False
        await self.run_update()
        self.adapter.stop.assert_not_called()
        self.adapter.play.assert_not_called()
        self.extension.cleanup_session.assert_awaited_once_with('restart failed')


if __name__ == '__main__':
    unittest.main()
