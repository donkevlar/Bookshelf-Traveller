"""Native page edits, attachment lifetime and stop ordering, without Discord access."""
import asyncio
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'Scripts'))
from ui_components import PaginationView


class TestPagination(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cover = Path(self.directory.name) / 'fixture.png'
        self.cover.write_bytes(b'fixture-artwork')
        self.files = []
        self.memory_covers = False
        self.edits = []
        self.tasks = []
        self.views = []
        self.message = SimpleNamespace(edit=AsyncMock(side_effect=self.record_edit))

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for view in self.views:
            view.stop()
        for file in self.files:
            file.close()
        self.directory.cleanup()

    async def record_edit(self, **kwargs):
        self.edits.append(kwargs)
        return self.message

    def interaction(self, user_id=10):
        return SimpleNamespace(
            user=SimpleNamespace(id=user_id),
            response=SimpleNamespace(is_done=Mock(return_value=False), defer=AsyncMock(),
                                     send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock(return_value=self.message)))

    async def artwork(self, index, page):
        source = io.BytesIO(self.cover.read_bytes()) if self.memory_covers else str(self.cover)
        file = discord.File(source, filename=f'cover-{index}.png')
        self.files.append(file)
        page.set_image(url=f'attachment://cover-{index}.png')
        return [file]

    def view(self, **kwargs):
        view = PaginationView([discord.Embed(title=f'Page {index}') for index in range(3)],
                              10, files_for_page=self.artwork, **kwargs)
        self.views.append(view)
        return view

    def task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def wait(self, event):
        await asyncio.wait_for(event.wait(), 2)

    async def test_memory_cover_streams_close_after_upload_or_upload_failure(self):
        self.memory_covers = True
        await self.view().send(self.interaction())
        self.assertTrue(self.files[-1].fp.closed)
        failed = self.interaction()
        failed.followup.send.side_effect = OSError('upload failed')
        with self.assertRaises(OSError):
            await self.view().send(failed)
        self.assertTrue(self.files[-1].fp.closed)

    async def test_initial_and_edits_use_fresh_files_and_clear_old_attachments(self):
        view = self.view()
        initial = self.interaction()
        await view.send(initial, ephemeral=True)
        initial.response.defer.assert_awaited_once_with(ephemeral=True)
        payload = initial.followup.send.call_args.kwargs
        self.assertEqual(payload['embed'].image.url, 'attachment://cover-0.png')
        self.assertTrue(payload['ephemeral'])
        await view.show_page(self.interaction(), 1)
        await view.show_page(self.interaction(), 0)
        self.assertEqual(len({id(file) for file in self.files}), 3)
        self.assertTrue(all(file.fp.closed for file in self.files))
        self.assertEqual(self.edits[-1]['embed'].title, 'Page 0')
        self.assertEqual(self.edits[-1]['attachments'], [self.files[-1]])
        self.assertFalse(view.pages[0].image.url)

    async def test_slow_old_page_cannot_replace_new_page(self):
        started, release = asyncio.Event(), asyncio.Event()
        view = self.view()
        await view.send(self.interaction())

        async def provider(index, page):
            if index == 1:
                started.set()
                await release.wait()
            return await self.artwork(index, page)

        view.files_for_page = provider
        old = self.task(view.show_page(self.interaction(), 1))
        await self.wait(started)
        await view.show_page(self.interaction(), 2)
        release.set()
        await old
        self.assertEqual([edit['embed'].title for edit in self.edits], ['Page 2'])
        self.assertTrue(all(file.fp.closed for file in self.files))

    async def test_timeout_during_fetch_never_restores_page_or_fetches_again(self):
        started, release = asyncio.Event(), asyncio.Event()
        view = self.view()
        await view.send(self.interaction())

        async def provider(index, page):
            started.set()
            await release.wait()
            return await self.artwork(index, page)

        view.files_for_page = provider
        pending = self.task(view.show_page(self.interaction(), 1))
        await self.wait(started)
        await view.on_timeout()
        release.set()
        await pending
        self.assertEqual(len(self.files), 2)
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(set(self.edits[0]), {'view'})
        self.assertTrue(all(button.disabled for button in view.children))
        self.assertTrue(all(file.fp.closed for file in self.files))

    async def test_close_finishes_after_an_already_started_edit(self):
        started, release = asyncio.Event(), asyncio.Event()
        view = self.view()
        await view.send(self.interaction())

        async def delayed_edit(**kwargs):
            if 'embed' in kwargs:
                started.set()
                await release.wait()
            return await self.record_edit(**kwargs)

        self.message.edit.side_effect = delayed_edit
        pending = self.task(view.show_page(self.interaction(), 1))
        await self.wait(started)
        closed = self.task(view.close())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(pending, closed)
        self.assertEqual(set(self.edits[-1]), {'view'})
        self.assertTrue(all(button.disabled for button in view.children))

    async def test_failed_upload_closes_owned_files(self):
        for stage in ['initial', 'edit']:
            with self.subTest(stage=stage):
                view = self.view()
                interaction = self.interaction()
                if stage == 'initial':
                    interaction.followup.send.side_effect = RuntimeError('upload failed')
                    action = view.send(interaction)
                else:
                    await view.send(interaction)
                    self.message.edit.side_effect = RuntimeError('upload failed')
                    action = view.show_page(self.interaction(), 1)
                with self.assertRaisesRegex(RuntimeError, 'upload failed'):
                    await action
                self.assertTrue(all(file.fp.closed for file in self.files))

    async def test_other_user_cannot_navigate_or_invoke_action(self):
        action = AsyncMock()
        view = self.view(action=action)
        await view.send(self.interaction())
        other = self.interaction(20)
        await view.show_page(other, 2)
        await view._run_action(other)
        action.assert_not_awaited()
        self.message.edit.assert_not_awaited()
        self.assertEqual(len(self.files), 1)

    async def test_action_uses_displayed_page_while_next_cover_is_pending(self):
        started, release = asyncio.Event(), asyncio.Event()
        action = AsyncMock()
        view = self.view(action=action, hide_on_close=True)
        view.pages[0].set_image(url='https://fixture.invalid/cover?token=fixture-secret')
        await view.send(self.interaction())

        async def provider(index, page):
            started.set()
            await release.wait()
            return await self.artwork(index, page)

        view.files_for_page = provider
        pending = self.task(view.show_page(self.interaction(), 1))
        await self.wait(started)
        interaction = self.interaction()
        await view._run_action(interaction)
        self.assertEqual(action.call_args.args[1].title, 'Page 0')
        self.assertEqual(action.call_args.args[1].image.url, 'attachment://cover-0.png')
        self.assertNotIn('fixture-secret', str(action.call_args.args[1].to_dict()))
        await view.close()
        release.set()
        await pending
        self.assertEqual(self.edits, [{'view': None}])


if __name__ == '__main__':
    unittest.main()
