import io
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import discord

from test_audio_import import import_audio


class TestAudioVolume(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio = import_audio()
        from voice_adapter import VoiceAdapter

        self.adapter = Mock(spec=VoiceAdapter)
        self.extension = object.__new__(self.audio.AudioPlayBack)
        self.audio.AudioPlayBack.__init__(
            self.extension, SimpleNamespace(voice_adapter=self.adapter)
        )
        # Discord PCM: signed 16-bit little-endian stereo, 48 kHz, 20 ms.
        self.frame = struct.pack('<hh', 12000, -8000) * 960
        self.streams = []
        self.sources = []

    def decoder_source(self, *args, **kwargs):
        stream = io.BytesIO(self.frame)
        self.streams.append(stream)
        self.addCleanup(stream.close)
        source = discord.PCMAudio(stream)
        source.cleanup = Mock(wraps=source.cleanup)
        self.sources.append(source)
        return source

    async def test_track_builder_applies_mute_half_and_unity_gain(self):
        track = {'url': 'fixture.pcm', 'startOffset': 0, 'duration': 60}
        controls = (
            (0.0, bytes(3840)),
            (0.5, struct.pack('<hh', 6000, -4000) * 960),
            (1.0, self.frame),
        )
        with patch.object(self.audio.discord, 'FFmpegPCMAudio', side_effect=self.decoder_source):
            for volume, expected in controls:
                with self.subTest(volume=volume):
                    self.extension.volume = volume
                    source = self.extension._build_track_audio(track, 0)
                    self.addCleanup(source.cleanup)
                    self.assertIsInstance(source, discord.PCMVolumeTransformer)
                    self.assertEqual(source.read(), expected)

    async def test_next_track_preserves_mute_and_closes_previous_source(self):
        self.extension.volume = 0.0
        self.extension.play_state = 'playing'
        self.extension.active_guild_id = 123
        self.extension.voice_state = None
        self.extension.audioTracks = [
            {'url': 'first.pcm', 'startOffset': 0, 'duration': 60},
            {'url': 'second.pcm', 'startOffset': 60, 'duration': 60},
        ]
        with patch.object(self.audio.discord, 'FFmpegPCMAudio', side_effect=self.decoder_source):
            previous = self.extension._build_track_audio(self.extension.audioTracks[0], 0)
            self.addCleanup(previous.cleanup)
            self.extension.audioObj = previous
            advanced = await self.extension._advance_to_next_track()
        replacement = self.extension.audioObj
        self.addCleanup(replacement.cleanup)
        self.assertTrue(advanced)
        self.assertIsNot(replacement, previous)
        self.adapter.play.assert_called_once_with(123, replacement)
        self.assertEqual(replacement.volume, 0.0)
        self.assertEqual(replacement.read(), bytes(3840))
        self.sources[0].cleanup.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
