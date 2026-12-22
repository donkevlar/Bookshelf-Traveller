import asyncio
import inspect
import os
import sys
import threading
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'Scripts')))

from voice_adapter import VoiceAdapter


class TestVoiceConnectionWait(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.adapter = VoiceAdapter(SimpleNamespace(loop=asyncio.get_running_loop()))
        self.event = threading.Event()
        self.adapter.connected_events[123] = self.event
        self.addCleanup(self.event.set)

    async def wait(self, timeout):
        # Compare the same behavior across the original synchronous API and
        # the awaitable candidate; a return-type change alone is not a failure.
        result = self.adapter.wait_connected(123, timeout=timeout)
        return await result if inspect.isawaitable(result) else result

    async def test_command_loop_can_signal_connection_while_waiting(self):
        # A blocking wait prevents this callback from running until timeout.
        asyncio.get_running_loop().call_soon(self.event.set)
        connected = await asyncio.wait_for(
            self.wait(timeout=1), timeout=2
        )
        self.assertTrue(connected)

    async def test_an_existing_connection_is_retained(self):
        self.event.set()
        self.assertTrue(await self.wait(timeout=0))

    async def test_timeout_reports_no_connection(self):
        self.assertFalse(await self.wait(timeout=0.01))

    async def test_cancelled_wait_does_not_hold_up_command_loop(self):
        waiting = asyncio.create_task(self.wait(timeout=1))
        await asyncio.sleep(0)
        waiting.cancel()
        self.event.set()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        callback = asyncio.Event()
        asyncio.get_running_loop().call_soon(callback.set)
        await asyncio.wait_for(callback.wait(), timeout=1)


if __name__ == '__main__':
    unittest.main()
