import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

from voice_adapter import VoiceAdapter


class TestVoiceAdapter(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.channel = Mock(spec=discord.VoiceChannel)
        self.channel.id = 20
        self.channel.name = 'Test voice'
        self.voice = Mock(spec=discord.VoiceClient)
        self.voice.channel = self.channel
        self.voice.is_connected.return_value = True
        self.voice.is_playing.return_value = False
        self.voice.is_paused.return_value = False
        self.voice.disconnect = AsyncMock()
        self.channel.connect = AsyncMock(return_value=self.voice)
        self.guild = SimpleNamespace(name='Test guild', get_channel=Mock(return_value=self.channel))
        self.client = SimpleNamespace(
            loop=asyncio.get_running_loop(), get_guild=Mock(return_value=self.guild)
        )
        self.adapter = VoiceAdapter(self.client)

    async def dispatch(self):
        # Wait behind the thread-safe dispatch and the task it schedules.
        for _ in range(2):
            done = self.client.loop.create_future()
            self.client.loop.call_soon(done.set_result, None)
            await done

    async def test_connection_gate_waits_for_success(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def connect():
            started.set()
            await release.wait()
            return self.voice

        self.channel.connect.side_effect = connect
        self.assertFalse(await self.adapter.wait_connected(10, timeout=0))
        self.adapter.connect(10, 20)
        await asyncio.wait_for(started.wait(), timeout=1)
        self.assertFalse(await self.adapter.wait_connected(10, timeout=0))
        release.set()
        await self.dispatch()
        self.channel.connect.assert_awaited_once_with()
        self.assertTrue(await self.adapter.wait_connected(10, timeout=0))
        self.adapter.connect(10, 20)
        await self.dispatch()
        self.channel.connect.assert_awaited_once_with()

    async def test_failed_connection_does_not_open_gate(self):
        self.channel.connect.side_effect = RuntimeError('test connection refused')
        with self.assertLogs('bot', level='ERROR'):
            self.adapter.connect(10, 20)
            await self.dispatch()
        self.assertFalse(await self.adapter.wait_connected(10, timeout=0))

    async def test_missing_guild_does_not_connect(self):
        self.client.get_guild.return_value = None
        with self.assertLogs('bot', level='ERROR'):
            self.adapter.connect(10, 20)
            await self.dispatch()
        self.channel.connect.assert_not_awaited()
        self.assertFalse(await self.adapter.wait_connected(10, timeout=0))

    async def test_play_delivers_source_and_completion_callback(self):
        self.adapter.voice_clients[10] = self.voice
        source = Mock(spec=discord.AudioSource)
        ended = Mock()
        self.adapter.play(10, source, on_end=ended)
        await self.dispatch()
        self.assertIs(self.voice.play.call_args.args[0], source)
        after = self.voice.play.call_args.kwargs['after']
        after(None)
        ended.assert_called_once_with(None)

    async def test_play_replaces_playing_and_paused_sources(self):
        self.adapter.voice_clients[10] = self.voice
        for playing, paused in ((True, False), (False, True)):
            with self.subTest(playing=playing, paused=paused):
                self.voice.reset_mock()
                self.voice.is_playing.return_value = playing
                self.voice.is_paused.return_value = paused
                source = Mock(spec=discord.AudioSource)
                self.adapter.play(10, source)
                await self.dispatch()
                calls = [call[0] for call in self.voice.mock_calls if call[0] in ('stop', 'play')]
                self.assertEqual(calls, ['stop', 'play'])
                self.assertIs(self.voice.play.call_args.args[0], source)

    async def test_pause_resume_and_stop_are_dispatched(self):
        self.adapter.voice_clients[10] = self.voice
        self.voice.is_playing.return_value = True
        self.adapter.pause(10)
        await self.dispatch()
        self.voice.pause.assert_called_once_with()
        self.voice.is_paused.return_value = True
        self.adapter.resume(10)
        self.adapter.stop(10)
        await self.dispatch()
        self.voice.resume.assert_called_once_with()
        self.voice.stop.assert_called_once_with()

    async def test_queued_stop_does_not_target_replacement_connection(self):
        self.adapter.voice_clients[10] = self.voice
        self.adapter.stop(10)
        replacement = Mock(spec=discord.VoiceClient)
        self.adapter.voice_clients[10] = replacement
        await self.dispatch()
        self.voice.stop.assert_not_called()
        replacement.stop.assert_not_called()

    async def test_queued_disconnect_preserves_replacement_connection_and_gate(self):
        self.adapter.connect(10, 20)
        await self.dispatch()
        self.adapter.disconnect(10)
        replacement = Mock(spec=discord.VoiceClient)
        replacement.disconnect = AsyncMock()
        self.adapter.voice_clients[10] = replacement
        await self.dispatch()
        self.voice.disconnect.assert_not_awaited()
        replacement.disconnect.assert_not_awaited()
        self.assertIs(self.adapter.voice_clients[10], replacement)
        self.assertTrue(await self.adapter.wait_connected(10, timeout=0))

    async def test_queued_cleanup_without_connection_leaves_later_connection(self):
        self.adapter.stop(10)
        self.adapter.disconnect(10)
        self.adapter.voice_clients[10] = self.voice
        await self.dispatch()
        self.voice.stop.assert_not_called()
        self.voice.disconnect.assert_not_awaited()
        self.assertIs(self.adapter.voice_clients[10], self.voice)

    async def test_disconnect_closes_gate_and_prevents_further_play(self):
        self.adapter.connect(10, 20)
        await self.dispatch()
        self.adapter.disconnect(10)
        await self.dispatch()
        self.voice.disconnect.assert_awaited_once_with(force=True)
        self.assertFalse(await self.adapter.wait_connected(10, timeout=0))
        with self.assertLogs('bot', level='ERROR'):
            self.adapter.play(10, Mock(spec=discord.AudioSource))
            await self.dispatch()
        self.voice.play.assert_not_called()


if __name__ == '__main__':
    unittest.main()
