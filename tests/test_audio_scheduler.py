"""Native timer ownership and initial-delay contracts; no gateway or API calls."""
import asyncio
import importlib
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))


class AudioScheduler(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix='!', intents=discord.Intents.none(), owner_ids={10})
        self.bot.voice_adapter = SimpleNamespace(voice_clients={})
        await self.bot.__aenter__()
        await self.bot.load_extension('audio')
        self.module = importlib.import_module('audio')
        self.cog = self.bot.get_cog('AudioPlayBack')

    async def asyncTearDown(self):
        if 'audio' in self.bot.extensions:
            await self.bot.unload_extension('audio')
        await self.bot.close()

    async def test_first_pause_schedules_the_native_timer(self):
        self.cog._start_inactivity_timer()
        self.assertIsNotNone(self.cog.auto_kill_session.get_task())
        self.assertTrue(self.cog.auto_kill_session.is_running())

    async def test_repeated_pause_replaces_timer_with_current_generation(self):
        observed = asyncio.get_running_loop().create_future()

        async def notification(cog, generation):
            if not observed.done():
                observed.set_result(generation)
            await asyncio.Event().wait()

        loop = self.cog.auto_kill_session
        loop.change_interval(seconds=0.001)
        loop.coro = notification
        self.cog._start_inactivity_timer()
        first = loop.get_task()
        self.assertIsNotNone(first)
        self.cog._start_inactivity_timer()
        expected_generation = self.cog._pause_generation
        await asyncio.gather(first, return_exceptions=True)
        self.assertEqual(await asyncio.wait_for(observed, 2), expected_generation)
        self.assertIsNot(loop.get_task(), first)
        self.assertTrue(first.cancelled())

    async def test_resume_during_pending_progress_update_keeps_one_timer(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def update(cog):
            entered.set()
            await release.wait()

        loop = self.cog.session_update
        loop.coro = update
        loop.start()
        first = loop.get_task()
        await asyncio.wait_for(entered.wait(), 1)
        self.cog.voice_state = SimpleNamespace(pause=Mock(), resume=Mock())
        self.cog.update_callback_embed = AsyncMock()
        interaction = SimpleNamespace()
        with patch.object(self.module, 'can_control_session', AsyncMock(return_value=True)):
            await self.cog.callback_pause_button(interaction)
            # stop() lets an in-flight update finish. Resume must not try to
            # start a second task while that first task is still running.
            await self.cog.callback_play_button(interaction)
        self.cog.voice_state.pause.assert_called_once_with()
        self.cog.voice_state.resume.assert_called_once_with()
        self.assertEqual(self.cog.play_state, 'playing')
        self.assertTrue(loop.is_running())
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        await asyncio.sleep(0)
        self.assertTrue(first.cancelled())
        self.assertIsNot(loop.get_task(), first)
        self.assertTrue(loop.is_running())
        self.assertFalse(loop.failed())

    async def test_initial_inactivity_wait_precedes_notification(self):
        waiting = asyncio.Event()
        release = asyncio.Event()
        notified = asyncio.Event()
        delays = []

        async def delay(seconds):
            delays.append(seconds)
            waiting.set()
            await release.wait()

        async def notification(cog, generation):
            notified.set()
            await asyncio.Event().wait()

        self.cog.auto_kill_session.coro = notification
        # Replace this module's external clock effect only. discord.py retains
        # its real asyncio module, real Loop, task and cancellation machinery.
        with patch.object(self.module, 'asyncio', wraps=asyncio) as clock:
            clock.sleep = AsyncMock(side_effect=delay)
            self.cog.auto_kill_session.start(self.cog._pause_generation)
            await asyncio.wait_for(waiting.wait(), 1)
            self.assertEqual(delays, [240.0])
            self.assertFalse(notified.is_set())
            release.set()
            await asyncio.wait_for(notified.wait(), 1)


if __name__ == '__main__':
    unittest.main()
