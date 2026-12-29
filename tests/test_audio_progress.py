"""Exercise periodic Audiobookshelf progress updates across voice reconnects."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_audio_import import import_audio


class TestAudioProgress(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio = import_audio()
        self.clients = {}
        adapter = SimpleNamespace(voice_clients=self.clients)
        self.player = object.__new__(self.audio.AudioPlayBack)
        self.audio.AudioPlayBack.__init__(self.player, SimpleNamespace(voice_adapter=adapter))
        self.player.active_guild_id = 123
        self.player.sessionID = "session"
        self.player.bookItemID = "book"
        self.player.stream_started = True
        self.player.play_state = "playing"
        self.player.currentTime = 25
        self.player.nextTime = 30
        self.voice = Mock()
        self.voice.is_playing.return_value = True
        self.sync = AsyncMock(return_value=(30, 100, 25, False))
        self.enterContext(patch.object(self.audio.c, "bookshelf_session_update", self.sync))
        self.enterContext(patch.object(self.audio.c, "bookshelf_get_current_chapter",
                                       AsyncMock(return_value=(None, [], False, False))))

    async def tick(self):
        await self.audio.AudioPlayBack.session_update.callback(self.player)

    async def test_missing_voice_client_preserves_progress(self):
        await self.tick()
        self.sync.assert_not_awaited()
        self.assertEqual(self.player.current_playback_time, 0)
        self.assertEqual(self.player.currentTime, 25)
        self.assertEqual(self.player.nextTime, 30)

    async def test_pending_position_syncs_once_after_reconnection(self):
        self.clients[123] = self.voice
        self.voice.is_connected.return_value = False
        await self.tick()
        self.sync.assert_not_awaited()
        self.assertEqual(self.player.current_playback_time, 0)
        self.assertEqual(self.player.currentTime, 25)
        self.assertEqual(self.player.nextTime, 30)

        self.voice.is_connected.return_value = True
        await self.tick()
        self.sync.assert_awaited_once()
        self.assertEqual(self.sync.await_args.kwargs["next_time"], 30)
        self.assertEqual(self.player.currentTime, 30)
        self.assertIsNone(self.player.nextTime)
