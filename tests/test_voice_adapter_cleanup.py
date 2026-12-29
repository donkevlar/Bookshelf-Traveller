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
        self.assertTrue(self.adapter.wait_connected(10, timeout=0))

    async def test_queued_cleanup_without_connection_leaves_later_connection(self):
        self.adapter.stop(10)
        self.adapter.disconnect(10)
        self.adapter.voice_clients[10] = self.voice
        await self.dispatch()
        self.voice.stop.assert_not_called()
        self.voice.disconnect.assert_not_awaited()
        self.assertIs(self.adapter.voice_clients[10], self.voice)
