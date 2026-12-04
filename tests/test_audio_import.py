import importlib
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import dotenv
import httpx
import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))


def import_audio():
    with patch.object(dotenv, 'load_dotenv', return_value=False), \
         patch('threading.Thread.start', side_effect=AssertionError('thread started')), \
         patch.object(requests.Session, 'request', side_effect=AssertionError('HTTP request')), \
         patch.object(httpx.Client, 'send', side_effect=AssertionError('HTTP request')), \
         patch.object(httpx.AsyncClient, 'send', side_effect=AssertionError('HTTP request')):
        import bookshelfAPI
        with patch.object(bookshelfAPI, 'bookshelf_test_connection',
                          side_effect=AssertionError('ABS startup check')):
            return importlib.import_module('audio')


class TestAudioImport(unittest.TestCase):
    def test_import_does_not_start_services(self):
        # A separate interpreter ensures an earlier test cannot hide the import
        # through sys.modules. Real interactions and discord imports remain.
        env = os.environ.copy()
        env['PYTHONPATH'] = os.pathsep.join([
            os.path.abspath(os.path.dirname(__file__)),
            os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')),
        ])
        result = subprocess.run(
            [sys.executable, '-B', '-c',
             "from test_audio_import import import_audio; import_audio()"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TestAudioAdapter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.audio = import_audio()
        from voice_adapter import VoiceAdapter

        self.adapter = Mock(spec=VoiceAdapter)
        # Exercise the real constructor without Extension's registration
        # machinery; no command callbacks or replacement library modules.
        self.extension = object.__new__(self.audio.AudioPlayBack)
        self.audio.AudioPlayBack.__init__(
            self.extension, SimpleNamespace(voice_adapter=self.adapter)
        )

    async def test_constructor_keeps_the_bot_adapter(self):
        self.assertIs(self.extension.voice_adapter, self.adapter)

    async def test_next_track_uses_the_bot_adapter(self):
        self.extension.play_state = 'playing'
        self.extension.active_guild_id = 123
        self.extension.audioTracks = [
            {'startOffset': 0}, {'startOffset': 60},
        ]
        source = Mock()
        with patch.object(self.extension, '_build_track_audio', return_value=source):
            advanced = await self.extension._advance_to_next_track()
        self.assertTrue(advanced)
        self.adapter.play.assert_called_once_with(123, source)
        self.assertEqual(self.extension.currentTrackIndex, 1)
        self.assertFalse(self.extension._advancing_track)


if __name__ == '__main__':
    unittest.main()
