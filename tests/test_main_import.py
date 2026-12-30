"""Single-client startup and resource lifetime, without a gateway or live service."""
import asyncio
import importlib
import runpy
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import discord
from discord.ext import commands
import dotenv
import httpx
import requests

SCRIPTS = Path(__file__).resolve().parent.parent / 'Scripts'
sys.path.insert(0, str(SCRIPTS))


def guards():
    stack = ExitStack()
    stack.enter_context(patch.object(dotenv, 'load_dotenv', return_value=False))
    stack.enter_context(patch('threading.Thread.start', side_effect=AssertionError('thread started')))
    stack.enter_context(patch.object(requests.Session, 'request', side_effect=AssertionError('HTTP request')))
    stack.enter_context(patch.object(httpx.Client, 'send', side_effect=AssertionError('HTTP request')))
    stack.enter_context(patch.object(httpx.AsyncClient, 'send', side_effect=AssertionError('HTTP request')))
    stack.enter_context(patch.object(discord.Client, 'login', AsyncMock(side_effect=AssertionError('Discord login'))))
    return stack


def load_main():
    sys.modules.pop('main', None)
    return importlib.import_module('main')


class TestMainStartup(unittest.TestCase):
    def setUp(self):
        self.stack = guards()
        self.addCleanup(self.stack.close)
        import bookshelfAPI
        import settings
        self.stack.enter_context(patch.object(settings, 'DISCORD_TOKEN', 'unused-test-token'))
        self.probe = self.stack.enter_context(patch.object(bookshelfAPI, 'bookshelf_test_connection'))
        self.run = self.stack.enter_context(patch.object(commands.Bot, 'run'))

    def test_import_does_not_probe_abs_or_start_discord(self):
        self.probe.side_effect = AssertionError('ABS startup probe')
        self.run.side_effect = AssertionError('Discord started')
        module = load_main()
        self.addCleanup(lambda: asyncio.run(module.bot.close()))
        self.assertIsInstance(module.bot, commands.Bot)
        self.assertIs(module.bot.voice_adapter.client, module.bot)
        self.probe.assert_not_called()
        self.run.assert_not_called()

    def test_script_checks_abs_before_running_the_shared_client(self):
        events = []
        def probe():
            events.append('probe')
            return 200
        self.probe.side_effect = probe
        self.run.side_effect = lambda *args, **kwargs: events.append('run')
        result = runpy.run_path(str(SCRIPTS / 'main.py'), run_name='__main__')
        self.addCleanup(lambda: asyncio.run(result['bot'].close()))
        self.assertEqual(events, ['probe', 'run'])
        self.run.assert_called_once_with('unused-test-token')

    def test_failed_abs_check_does_not_start_discord(self):
        self.probe.return_value = 503
        with patch('time.sleep', return_value=None), self.assertRaises(SystemExit) as failed:
            runpy.run_path(str(SCRIPTS / 'main.py'), run_name='__main__')
        self.assertEqual(failed.exception.code, 1)
        self.run.assert_not_called()


class TestMainLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = guards()
        self.addCleanup(self.stack.close)
        self.module = load_main()
        self.bot = self.module.bot
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.close)

    async def test_voice_uses_the_command_client_and_running_loop(self):
        self.assertIs(self.bot.voice_adapter.client, self.bot)
        self.assertIs(self.bot.loop, asyncio.get_running_loop())
        self.assertTrue(self.bot.intents.voice_states)

    async def test_setup_selects_every_mode_before_sync(self):
        for admin, multi in [(False, False), (True, False), (False, True), (True, True)]:
            with self.subTest(admin=admin, multi=multi):
                calls = []
                async def load(name):
                    calls.append(name)
                async def sync():
                    calls.append('sync')
                with patch.object(self.module, 'conn_test', AsyncMock(return_value=admin)), \
                     patch.object(self.module, 'MULTI_USER', multi), \
                     patch.object(self.bot, 'load_extension', AsyncMock(side_effect=load)), \
                     patch.object(self.bot.tree, 'sync', AsyncMock(side_effect=sync)):
                    await self.bot.setup_hook()
                expected = ['default_commands', 'context-menus', 'subscription_task', 'wishlist', 'audio']
                if admin and not multi:
                    expected.append('administration')
                if multi:
                    expected.append('multi_user')
                self.assertEqual(calls, expected + ['sync'])

    async def test_ready_reconnect_and_close_keep_one_resource_lifetime(self):
        import subscription_task
        import wishlist
        watcher = Mock()
        owner = SimpleNamespace(send=AsyncMock())
        entered = asyncio.Event()
        release = asyncio.Event()
        async def application_info():
            entered.set()
            await release.wait()
            return SimpleNamespace(owner=owner)
        with patch.object(wishlist, 'initialize_database', AsyncMock()) as init_wishlist, \
             patch.object(subscription_task, 'initialize_task_database', AsyncMock()) as init_tasks, \
             patch.object(wishlist, 'close_database', AsyncMock()) as close_wishlist, \
             patch.object(subscription_task, 'close_task_database', AsyncMock()) as close_tasks, \
             patch.object(subscription_task.SubscriptionTask, 'tasks_startup', AsyncMock()), \
             patch.object(self.module, 'SettingsWatcher', return_value=watcher), \
             patch.object(self.module, 'MULTI_USER', False), \
             patch.object(self.module, 'INITIALIZED_MSG', False), \
             patch.object(self.bot, 'application_info', AsyncMock(side_effect=application_info)), \
             patch.object(type(self.bot), 'application', new_callable=PropertyMock, return_value=None):
            await self.bot.add_cog(wishlist.WishList(self.bot))
            await self.bot.add_cog(subscription_task.SubscriptionTask(self.bot))
            first = asyncio.create_task(self.bot.on_ready())
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(self.bot.on_ready())
            await asyncio.sleep(0)
            try:
                init_wishlist.assert_awaited_once_with()
                init_tasks.assert_awaited_once_with()
            finally:
                release.set()
                await asyncio.gather(first, second)
            self.bot.dispatch('disconnect')
            await asyncio.sleep(0)
            await self.bot.on_ready()
            init_wishlist.assert_awaited_once_with()
            init_tasks.assert_awaited_once_with()
            watcher.start.assert_called_once_with()
            close_wishlist.assert_not_awaited()
            close_tasks.assert_not_awaited()
            watcher.stop.assert_not_called()
            await self.bot.close()
            await self.bot.close()
            close_wishlist.assert_awaited_once_with()
            close_tasks.assert_awaited_once_with()
            watcher.stop.assert_called_once_with()
            self.assertTrue(self.bot.is_closed())
            await self.bot.on_ready()
            init_wishlist.assert_awaited_once_with()
            init_tasks.assert_awaited_once_with()

    async def test_ready_failure_unloads_owned_state(self):
        import subscription_task
        import wishlist
        watcher = Mock()
        watcher.start.side_effect = RuntimeError('fixture')
        with patch.object(wishlist, 'initialize_database', AsyncMock()), \
             patch.object(subscription_task, 'initialize_task_database', AsyncMock()), \
             patch.object(wishlist, 'close_database', AsyncMock()) as close_wishlist, \
             patch.object(subscription_task, 'close_task_database', AsyncMock()) as close_tasks, \
             patch.object(subscription_task.SubscriptionTask, 'tasks_startup', AsyncMock()), \
             patch.object(self.module, 'SettingsWatcher', return_value=watcher):
            await self.bot.add_cog(wishlist.WishList(self.bot))
            await self.bot.add_cog(subscription_task.SubscriptionTask(self.bot))
            with self.assertRaisesRegex(RuntimeError, 'fixture'):
                await self.bot.on_ready()
            close_wishlist.assert_awaited_once_with()
            close_tasks.assert_awaited_once_with()
            self.assertTrue(self.bot.is_closed())


if __name__ == '__main__':
    unittest.main()
