"""Offline native voice transport contracts for the audio SDK port.

The command/control migration must also make import_audio constructible before
these can qualify the complete extension. No gateway or voice join is started.
"""
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from test_audio_import import import_audio
from voice_adapter import VoiceAdapter


class TestNativeAudioTransport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio = import_audio()
        self.client = discord.Client(intents=discord.Intents.none())
        self.guild = discord.Guild(
            data={"id": "123", "name": "offline", "roles": [],
                  "emojis": [], "stickers": [], "features": [],
                  "owner_id": "456"}, state=self.client._connection)
        self.channel = discord.VoiceChannel(
            state=self.client._connection, guild=self.guild,
            data={"id": "789", "name": "offline voice", "type": 2,
                  "position": 0, "permission_overwrites": [],
                  "bitrate": 64000, "user_limit": 0})
        self.voice = discord.VoiceClient(self.client, self.channel)
        self.adapter = VoiceAdapter(self.client)
        self.adapter.voice_clients[self.guild.id] = self.voice
        self.extension = object.__new__(self.audio.AudioPlayBack)
        self.audio.AudioPlayBack.__init__(
            self.extension, SimpleNamespace(voice_adapter=self.adapter))

    async def asyncTearDown(self):
        await self.client.close()

    async def test_connection_retains_native_client_without_shim(self):
        with patch.object(self.adapter, "connect") as connect, \
             patch.object(self.adapter, "wait_connected", new_callable=AsyncMock,
                          return_value=True) as wait, \
             patch.object(self.voice, "is_connected", return_value=True):
            voice = await self.extension._connect_voice(self.guild.id, self.channel)
        self.assertIsInstance(voice, discord.VoiceClient)
        self.assertIs(self.extension.voice_state, self.voice)
        connect.assert_called_once_with(123, 789)
        wait.assert_awaited_once_with(123, timeout=10.0)

    async def test_connection_in_another_channel_does_not_publish_a_session(self):
        # The adapter signals readiness per guild, even when requests target different channels.
        requested = SimpleNamespace(id=self.channel.id + 1)
        with patch.object(self.adapter, "connect"), \
             patch.object(self.adapter, "wait_connected", new_callable=AsyncMock, return_value=True), \
             patch.object(self.voice, "is_connected", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "requested channel"):
                await self.extension._connect_voice(self.guild.id, requested)
        self.assertIsNone(self.extension.voice_state)
        self.assertIsNone(self.extension.active_guild_id)

    async def test_timeout_does_not_publish_a_voice_session(self):
        with patch.object(self.adapter, "connect"), \
             patch.object(self.adapter, "wait_connected", new_callable=AsyncMock,
                          return_value=False):
            with self.assertRaisesRegex(RuntimeError, "Timed out"):
                await self.extension._connect_voice(self.guild.id, self.channel)
        self.assertIsNone(self.extension.voice_state)
        self.assertIsNone(self.extension.active_guild_id)

    async def test_missing_native_client_is_not_a_successful_connection(self):
        self.adapter.voice_clients.clear()
        with patch.object(self.adapter, "connect"), \
             patch.object(self.adapter, "wait_connected", new_callable=AsyncMock,
                          return_value=True):
            with self.assertRaisesRegex(RuntimeError, "connected client"):
                await self.extension._connect_voice(self.guild.id, self.channel)
        self.assertIsNone(self.extension.voice_state)

    async def test_audio_source_and_eof_callback_stay_with_adapter(self):
        source = discord.PCMAudio(io.BytesIO(b""))
        callback = Mock()
        source._on_end = callback
        self.extension.active_guild_id = self.guild.id
        self.extension.voice_state = self.voice
        self.extension.play_state = 'playing'
        self.extension.audioTracks = [{'startOffset': 0}, {'startOffset': 60}]
        try:
            with patch.object(self.adapter, "play") as play, \
                 patch.object(self.extension, '_build_track_audio', return_value=source):
                self.assertTrue(await self.extension._advance_to_next_track())
            play.assert_called_once_with(123, source)
            self.assertIs(source._on_end, callback)
        finally:
            source.cleanup()
