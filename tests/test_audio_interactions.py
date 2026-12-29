"""Offline callback effects against native-only Discord interaction surfaces."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord import app_commands

from test_audio_import import import_audio


class InteractionFixture:
    def interaction(self, done=False):
        # SDK specs forbid legacy context send/defer/edit_origin/author methods.
        ctx = Mock(spec=discord.Interaction)
        ctx.user = SimpleNamespace(name="listener", roles=[], accent_color=None,
                                   voice=SimpleNamespace(channel=SimpleNamespace(id=8)))
        ctx.client = self.bot
        ctx.guild = SimpleNamespace(id=7, name="Fixture Guild")
        ctx.guild_id = 7
        ctx.channel_id = 9
        ctx.data = {"values": ["1"]}
        ctx.response = Mock(spec=discord.InteractionResponse)
        ctx.response.is_done.return_value = done
        async def acknowledge(*args, **kwargs):
            if ctx.response.is_done():
                raise AssertionError("interaction acknowledged twice")
            ctx.response.is_done.return_value = True
            return SimpleNamespace(resource=None)  # Not a playback Message.
        ctx.response.send_message = AsyncMock(side_effect=acknowledge)
        ctx.response.edit_message = AsyncMock(side_effect=acknowledge)
        ctx.response.defer = AsyncMock(side_effect=acknowledge)
        ctx.followup = Mock(spec=discord.Webhook)
        message = Mock(spec=discord.Message)
        message.id = 123
        message.attachments = []
        ctx.message = message
        message.channel = SimpleNamespace(id=9)
        ctx.followup.send = AsyncMock(return_value=message)
        ctx.original_response = AsyncMock(return_value=message)
        ctx.edit_original_response = AsyncMock(return_value=message)
        ctx.delete_original_response = AsyncMock()
        return ctx, message


class AudioInteractions(InteractionFixture, unittest.IsolatedAsyncioTestCase):
    async def test_podcast_transition_without_context_returns_false(self):
        self.cog.podcastEpisodes = []
        self.cog.currentEpisodeIndex = None
        self.assertFalse(await self.cog.move_to_podcast_episode(relative_move=1))

    async def test_failed_podcast_session_returns_false(self):
        self.cog.podcastEpisodes = [{'id': 'first'}, {'id': 'next', 'title': 'Next'}]
        self.cog.currentEpisodeIndex = 0
        for arguments in ({'target_index': 1}, {'relative_move': 1}):
            with self.subTest(arguments=arguments), \
                    patch.object(self.audio.c, 'bookshelf_close_session', AsyncMock()), \
                    patch.object(self.cog, 'build_session', AsyncMock(side_effect=OSError('Unavailable'))):
                self.assertFalse(await self.cog.move_to_podcast_episode(**arguments))

    async def test_media_transitions_discard_previous_cover(self):
        for media in ('series', 'podcast'):
            for arguments in ({'target_index': 1},
                              {'direction': 'next'} if media == 'series' else {'relative_move': 1}):
                with self.subTest(media=media, arguments=arguments):
                    self.cog.cover_image = 'https://old.invalid/cover?token=synthetic-secret'
                    self.cog.bookItemID = 'podcast' if media == 'podcast' else 'first-book'
                    self.cog.seriesList = ['first-book', 'next-book']
                    self.cog.seriesIndex = 0
                    self.cog.podcastEpisodes = [{'id': 'first-episode'},
                                                {'id': 'next-episode', 'title': 'Next episode'}]
                    self.cog.currentEpisodeIndex = 0
                    with patch.object(self.cog, 'build_session', AsyncMock(
                            return_value=(SimpleNamespace(), 0, 'next-session', 'Next', 100))), \
                            patch.object(self.cog, '_start_session_update'), \
                            patch.object(self.audio.c, 'bookshelf_get_podcast_episodes', AsyncMock(
                                return_value=[{'id': 'new-episode'}, *self.cog.podcastEpisodes])), \
                            patch.object(self.audio.c, 'bookshelf_close_session', AsyncMock()), \
                            patch.object(self.audio.c, 'bookshelf_item_progress', AsyncMock(
                                return_value={'finished': 'False'})), \
                            patch.object(self.audio.c, 'bookshelf_get_current_chapter', AsyncMock(
                                return_value=({'title': 'Chapter'}, [], False, False))):
                        transition = (self.cog.move_to_series_book if media == 'series'
                                      else self.cog.move_to_podcast_episode)
                        self.assertTrue(await transition(**arguments))
                    if media == 'podcast':
                        self.assertEqual(self.cog.currentEpisodeTitle, 'Next episode')
                    self.assertEqual(self.cog.cover_image, '')

    async def test_refreshed_card_uploads_its_own_cover_without_server_token(self):
        ctx, message = self.interaction()
        self.cog.bookItemID = 'current-book'
        self.cog.cover_image = 'https://old.invalid/cover?token=synthetic-secret'
        with patch.object(self.audio.c, 'bookshelf_get_current_chapter', AsyncMock(
                return_value=({'title': 'Chapter'}, [], False, False))), \
                patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                    return_value=(b'cover', 'image/png'))) as artwork, \
                patch('utils.can_control_session', AsyncMock(return_value=True)):
            await self.audio.AudioPlayBack.refresh_play_card.callback(self.cog, ctx)
        artwork.assert_awaited_once_with('current-book')
        ctx.response.defer.assert_awaited_once_with(ephemeral=True)
        payload = ctx.followup.send.await_args.kwargs
        self.assertEqual(payload['embed'].image.url, 'attachment://' + payload['files'][0].filename)
        self.assertNotIn('synthetic-secret', str(payload['embed'].to_dict()))
        self.assertTrue(payload['files'][0].fp.closed)

    async def test_manual_cards_remain_available_when_artwork_fails(self):
        self.cog.currentSeries = {'name': 'Fixture series'}
        self.cog.seriesList = ['book']
        self.cog.seriesIndex = 0
        self.cog.bookItemID = 'book'
        self.cog.voice_state.channel = SimpleNamespace(mention='#voice', members=[1, 2])
        for command in ('refresh_play_card', 'series_info_command', 'announce_playback'):
            for done in (False, True):
                with self.subTest(command=command, acknowledged=done):
                    ctx, message = self.interaction(done=done)
                    with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                            side_effect=ConnectionError('fixture artwork unavailable'))), \
                            patch.object(self.audio.c, 'bookshelf_get_current_chapter', AsyncMock(
                                return_value=({'title': 'Chapter'}, [], False, False))), \
                            patch.object(self.audio.c, 'bookshelf_get_item_details', AsyncMock(return_value={})), \
                            patch('utils.can_control_session', AsyncMock(return_value=True)):
                        await getattr(self.cog, command).callback(self.cog, ctx)
                    ctx.followup.send.assert_awaited_once()
                    payload = ctx.followup.send.await_args.kwargs
                    self.assertEqual(payload['files'], [])
                    self.assertIsNone(payload['embed'].image.url)
                    self.assertEqual(payload.get('ephemeral'), command != 'announce_playback')
                    if command == 'announce_playback':
                        self.assertIs(self.cog.announcement_message, message)
                    ctx.response.send_message.assert_not_awaited()

    def setUp(self):
        self.audio = import_audio()
        self.bot = SimpleNamespace(voice_adapter=Mock(), is_ready=Mock(return_value=True),
                                   change_presence=AsyncMock(), is_owner=AsyncMock(return_value=False))
        self.cog = self.audio.AudioPlayBack(self.bot)
        self.cog.sessionOwner = "listener"
        self.cog.bookDuration = 100
        self.cog.bookTitle = "Fixture"
        self.cog.currentChapterTitle = "Chapter"
        self.cog.play_state = "playing"
        self.cog.voice_state = Mock()
        self.cog.audioObj = SimpleNamespace(volume=0.5)
        self.cog.session_update = Mock()
        self.cog.auto_kill_session = Mock()
        self.cog.auto_kill_session.is_running.return_value = False

    async def test_volume_command_responds_then_follows_up_without_reacknowledging(self):
        ctx, _ = self.interaction()
        self.assertIsInstance(self.cog.volume_adjuster, app_commands.Command)
        with patch("utils.can_control_session", new=AsyncMock(return_value=True)):
            await self.cog.volume_adjuster.callback(self.cog, ctx, 0)
            await self.cog.volume_adjuster.callback(self.cog, ctx, 75)
        ctx.response.send_message.assert_awaited_once_with(content="Volume set to: muted", ephemeral=True)
        ctx.followup.send.assert_awaited_once_with(content="Volume set to: 75%", ephemeral=True)
        self.assertEqual(self.cog.audioObj.volume, 0.75)

    async def test_component_edits_original_before_and_after_acknowledgment(self):
        ctx, _ = self.interaction()
        await self.cog.update_callback_embed(ctx)
        sent = ctx.response.edit_message.await_args.kwargs
        self.assertIsInstance(sent["embed"], discord.Embed)
        self.assertIsInstance(sent["view"], discord.ui.View)
        await self.cog.update_callback_embed(ctx, update_buttons=False)
        ctx.edit_original_response.assert_awaited_once()
        self.assertNotIn("view", ctx.edit_original_response.await_args.kwargs)
        ctx.followup.send.assert_not_awaited()
        sent["view"].stop()

    async def test_component_edits_retain_only_the_selected_item_cover_without_fetching(self):
        self.cog.bookItemID = 'book'
        self.cog.cover_image = 'https://old.invalid/?token=synthetic-secret'
        for item in ('book', 'previous'):
            with self.subTest(item=item):
                ctx, message = self.interaction()
                attachment = discord.Attachment(data={
                    'id': '1', 'filename': f'bookshelf-cover-image-{item}.png', 'size': 1,
                    'url': 'https://cdn.invalid/cover', 'proxy_url': 'https://cdn.invalid/proxy',
                }, state=SimpleNamespace(http=None))
                message.attachments = [attachment]
                with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock()) as artwork:
                    await self.cog.update_callback_embed(ctx)
                artwork.assert_not_awaited()
                payload = ctx.response.edit_message.await_args.kwargs
                self.assertEqual(payload['attachments'], [attachment] if item == 'book' else [])
                self.assertEqual(payload['embed'].image.url,
                                 'attachment://' + attachment.filename if item == 'book' else None)
                self.assertNotIn('synthetic-secret', str(payload['embed'].to_dict()))
                payload['view'].stop()

    async def test_stop_clears_and_deletes_same_component_original(self):
        ctx, _ = self.interaction()
        with patch.object(self.audio, "can_control_session", new=AsyncMock(return_value=True)), \
             patch.object(self.cog, "cleanup_session", new=AsyncMock()) as cleanup:
            await self.cog.callback_stop_button(ctx)
        ctx.response.edit_message.assert_awaited_once_with(view=None)
        ctx.delete_original_response.assert_awaited_once_with()
        ctx.followup.send.assert_not_awaited()
        cleanup.assert_awaited_once_with("manual stop button")

    async def test_unauthorized_pause_does_not_touch_playback(self):
        ctx, _ = self.interaction()
        with patch.object(self.audio, "can_control_session", new=AsyncMock(return_value=False)):
            await self.cog.callback_pause_button(ctx)
        ctx.response.send_message.assert_awaited_once_with(
            "You don't have permission to control this session.", ephemeral=True)
        self.cog.voice_state.pause.assert_not_called()

    async def test_pause_resume_and_volume_keep_engine_and_original_target(self):
        with patch.object(self.audio, "can_control_session", new=AsyncMock(return_value=True)), \
             patch.object(self.cog, "_start_inactivity_timer") as timer:
            ctx, _ = self.interaction()
            await self.cog.callback_pause_button(ctx)
            self.assertEqual(self.cog.play_state, "paused")
            self.cog.voice_state.pause.assert_called_once()
            timer.assert_called_once()
            ctx, _ = self.interaction()
            await self.cog.callback_play_button(ctx)
            self.assertEqual(self.cog.play_state, "playing")
            self.cog.voice_state.resume.assert_called_once()
            ctx, _ = self.interaction()
            await self.cog.callback_volume_up_button(ctx)
            self.assertAlmostEqual(self.cog.audioObj.volume, 0.6)
            ctx.response.edit_message.assert_awaited_once()
            ctx.followup.send.assert_not_awaited()

    async def test_selection_uses_native_values_and_existing_engine(self):
        self.cog.currentSeries = {"id": "series", "name": "Fixture Series"}
        self.cog.seriesList = ["first", "second"]
        self.cog.seriesIndex = 0
        self.cog.audioObj = object()
        ctx, _ = self.interaction()
        with patch.object(self.audio, "can_control_session", new=AsyncMock(return_value=True)), \
             patch.object(self.audio.c, "bookshelf_get_item_details", new=AsyncMock(return_value={"title": "Second"})), \
             patch.object(self.cog, "move_to_series_book", new=AsyncMock(return_value=True)) as move:
            await self.cog.series_select_callback(ctx)
        move.assert_awaited_once_with(target_index=1)
        self.bot.voice_adapter.play.assert_called_once_with(self.cog.active_guild_id, self.cog.audioObj)
        ctx.response.edit_message.assert_awaited_once()

    async def test_component_seek_defers_update_and_edits_original(self):
        ctx, _ = self.interaction()
        with patch.object(self.audio, "can_control_session", new=AsyncMock(return_value=True)), \
             patch.object(self.cog, "shared_seek", new=AsyncMock(return_value=None)) as seek:
            await self.cog.shared_seek_callback(ctx, 30, True)
        ctx.response.defer.assert_awaited_once_with(thinking=False)
        seek.assert_awaited_once_with(30, is_forward=True)
        ctx.edit_original_response.assert_awaited_once_with(content="📚 Book completed!")
        ctx.followup.send.assert_not_awaited()

    async def test_progress_edit_retains_uploaded_cover_without_refetching(self):
        attachment = discord.Attachment(data={
            'id': '1', 'filename': 'bookshelf-cover-image-book.png', 'size': 1,
            'url': 'https://cdn.invalid/cover', 'proxy_url': 'https://cdn.invalid/cover',
        }, state=SimpleNamespace(http=None))
        updated = SimpleNamespace(attachments=[attachment])
        message = SimpleNamespace(id=5, guild=SimpleNamespace(name='Fixture Guild'),
                                  attachments=[attachment], edit=AsyncMock(return_value=updated))
        self.cog.announcement_message = message
        self.cog.bookItemID = 'book'
        self.cog.cover_image = 'https://old.invalid/?token=secret'
        self.cog.stream_started = True
        self.cog.context_voice_channel = SimpleNamespace(mention='#voice', members=[1, 2])
        self.cog._last_patch_timestamps = {5: self.audio.datetime(2000, 1, 1)}
        with patch.object(self.audio.c, 'bookshelf_session_update', AsyncMock(
                return_value=(10, 100, 10, False))), \
                patch.object(self.audio.c, 'bookshelf_get_current_chapter', AsyncMock(
                    return_value=(None, [], False, False))), \
                patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock()) as artwork:
            await self.audio.AudioPlayBack.session_update.coro(self.cog)
        message.edit.assert_awaited_once()
        sent = message.edit.await_args.kwargs
        self.assertEqual(sent['embed'].image.url, 'attachment://' + attachment.filename)
        self.assertEqual(sent['attachments'], [attachment])
        self.assertNotIn('secret', str(sent['embed'].to_dict()))
        self.assertIs(self.cog.announcement_message, updated)
        artwork.assert_not_awaited()

    def announcement_fixture(self, *, uploaded=False):
        attachment = discord.Attachment(data={
            'id': '1', 'filename': 'bookshelf-cover-image-book.png', 'size': 1,
            'url': 'https://cdn.invalid/cover', 'proxy_url': 'https://cdn.invalid/cover',
        }, state=SimpleNamespace(http=None))
        updated = SimpleNamespace(id=5, guild=SimpleNamespace(name='Fixture Guild'),
                                  attachments=[attachment] if uploaded else [], edit=AsyncMock())
        updated.edit.return_value = updated
        message = SimpleNamespace(id=5, guild=SimpleNamespace(name='Fixture Guild'),
                                  attachments=[], edit=AsyncMock(return_value=updated))
        self.cog.announcement_message = message
        self.cog.sessionID = 'session'
        self.cog.episodeId = None
        self.cog.bookItemID = 'book'
        self.cog.stream_started = True
        self.cog.context_voice_channel = SimpleNamespace(mention='#voice', members=[1, 2])
        self.cog._last_patch_timestamps = {5: self.audio.datetime(2000, 1, 1)}
        return message, updated

    async def artwork_tick(self):
        with patch.object(self.audio.c, 'bookshelf_session_update', AsyncMock(
                return_value=(10, 100, 10, False))), \
                patch.object(self.audio.c, 'bookshelf_get_current_chapter', AsyncMock(
                    return_value=(None, [], False, False))):
            await self.audio.AudioPlayBack.session_update.coro(self.cog)

    async def test_absent_artwork_is_not_refetched_on_later_progress_updates(self):
        message, updated = self.announcement_fixture()
        with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(return_value=None)) as artwork:
            await self.artwork_tick()
            self.cog._last_patch_timestamps[5] = self.audio.datetime(2000, 1, 1)
            await self.artwork_tick()
        artwork.assert_awaited_once_with('book')
        message.edit.assert_awaited_once()
        updated.edit.assert_awaited_once()

    async def test_failed_artwork_retries_and_closes_the_successful_upload(self):
        import httpx
        message, updated = self.announcement_fixture(uploaded=True)
        with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                side_effect=[httpx.ConnectError('fixture connection'), (b'image', 'image/png')])) as artwork:
            await self.artwork_tick()
            message.edit.assert_not_awaited()
            await self.artwork_tick()
            files = message.edit.await_args.kwargs['attachments']
            self.assertTrue(all(file.fp.closed for file in files if isinstance(file, discord.File)))
            self.cog._last_patch_timestamps[5] = self.audio.datetime(2000, 1, 1)
            await self.artwork_tick()
        self.assertEqual(artwork.await_count, 2)
        self.assertIs(self.cog.announcement_message, updated)
        updated.edit.assert_awaited_once()

    async def test_cover_error_with_404_in_url_keeps_announcement_for_retry(self):
        import httpx
        message, updated = self.announcement_fixture(uploaded=True)
        response = httpx.Response(403, request=httpx.Request(
            'GET', 'https://covers.invalid/items/book-404/cover'))
        error = httpx.HTTPStatusError('Forbidden: book-404', request=response.request, response=response)
        with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                side_effect=[error, (b'image', 'image/png')])) as artwork:
            await self.artwork_tick()
            self.assertIs(self.cog.announcement_message, message)
            message.edit.assert_not_awaited()
            await self.artwork_tick()
        self.assertEqual(artwork.await_count, 2)
        self.assertIs(self.cog.announcement_message, updated)
        message.edit.assert_awaited_once()

    async def test_deleted_announcement_is_cleared_and_upload_is_closed(self):
        message, _ = self.announcement_fixture(uploaded=True)
        message.edit.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason='Not Found'), {'message': 'Unknown Message', 'code': 10008})
        with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                return_value=(b'image', 'image/png'))):
            await self.artwork_tick()
        self.assertIsNone(self.cog.announcement_message)
        self.assertIsNone(self.cog._announcement_cover_selection)
        self.assertTrue(message.edit.await_args.kwargs['attachments'][0].fp.closed)

    async def test_delayed_missing_message_error_does_not_clear_new_announcement(self):
        message, _ = self.announcement_fixture(uploaded=True)
        replacement = SimpleNamespace(id=7)
        async def edit(**kwargs):
            self.cog.announcement_message = replacement
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'),
                                   {'message': 'Unknown Message', 'code': 10008})
        message.edit.side_effect = edit
        with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                return_value=(b'image', 'image/png'))):
            await self.artwork_tick()
        self.assertIs(self.cog.announcement_message, replacement)
        self.assertTrue(message.edit.await_args.kwargs['attachments'][0].fp.closed)

    async def test_failed_upload_closes_files_and_remains_eligible_for_retry(self):
        message, updated = self.announcement_fixture(uploaded=True)
        message.edit.side_effect = [RuntimeError('fixture upload failure'), updated]
        with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                return_value=(b'image', 'image/png'))) as artwork:
            await self.artwork_tick()
            first = message.edit.await_args.kwargs['attachments'][0]
            self.assertTrue(first.fp.closed)
            await self.artwork_tick()
        second = message.edit.await_args.kwargs['attachments'][0]
        self.assertTrue(second.fp.closed)
        self.assertIsNot(first, second)
        self.assertEqual(artwork.await_count, 2)
        self.assertIs(self.cog.announcement_message, updated)

    async def test_stale_artwork_is_not_published_and_its_file_is_closed(self):
        import ui_components
        for changed in ('bookItemID', 'sessionID', 'episodeId', 'announcement_message'):
            with self.subTest(changed=changed):
                message, _ = self.announcement_fixture()
                created = []
                replacement = SimpleNamespace(id=7)
                async def acquire(item):
                    await asyncio.sleep(0)
                    setattr(self.cog, changed, replacement if changed == 'announcement_message' else 'changed')
                    return b'image', 'image/png'
                def upload(*args, **kwargs):
                    file = discord.File(*args, **kwargs)
                    created.append(file)
                    return file
                with patch.object(self.audio.c, 'bookshelf_cover_bytes', side_effect=acquire), \
                        patch.object(ui_components, 'File', side_effect=upload):
                    await self.artwork_tick()
                message.edit.assert_not_awaited()
                self.assertEqual(len(created), 1)
                self.assertTrue(created[0].fp.closed)

    async def test_delayed_edit_does_not_replace_a_newer_announcement(self):
        message, updated = self.announcement_fixture(uploaded=True)
        replacement = SimpleNamespace(id=7)
        async def edit(**kwargs):
            self.cog.announcement_message = replacement
            return updated
        message.edit.side_effect = edit
        with patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(
                return_value=(b'image', 'image/png'))):
            await self.artwork_tick()
        self.assertIs(self.cog.announcement_message, replacement)
        files = message.edit.await_args.kwargs['attachments']
        self.assertTrue(all(file.fp.closed for file in files if isinstance(file, discord.File)))

    async def test_series_info_uploads_fresh_artwork_instead_of_cached_token_url(self):
        self.cog.currentSeries = {"name": "Fixture series"}
        self.cog.seriesList = ["book-1"]
        self.cog.seriesIndex = 0
        self.cog.bookItemID = "book-1"
        self.cog.bookTitle = "Fixture book"
        self.cog.cover_image = "https://old.invalid/cover?token=synthetic-secret"
        for done in (False, True):
            with self.subTest(acknowledged=done):
                ctx, _ = self.interaction(done=done)
                with patch.object(self.audio.c, "bookshelf_cover_bytes", new=AsyncMock(
                        return_value=(b"cover", "image/png"))) as artwork:
                    await self.cog.series_info_command.callback(self.cog, ctx)
                artwork.assert_awaited_once_with("book-1")
                sent = ctx.followup.send.await_args.kwargs
                self.assertTrue(sent["ephemeral"])
                self.assertNotIn("synthetic-secret", str(sent["embed"].to_dict()))
                self.assertEqual(sent["embed"].image.url,
                                 "attachment://" + sent["files"][0].filename)
                self.assertIsInstance(sent["files"][0], discord.File)
                self.assertTrue(sent["files"][0].fp.closed)
                ctx.response.send_message.assert_not_awaited()
                if done:
                    ctx.response.defer.assert_not_awaited()
                else:
                    ctx.response.defer.assert_awaited_once_with(ephemeral=True)

    async def test_announcement_captures_message_for_first_and_followup_send(self):
        self.cog.voice_state.channel = SimpleNamespace(mention="#voice", members=[1, 2])
        self.cog.cover_image = "https://example.invalid/cover.jpg"
        for done in (False, True):
            ctx, message = self.interaction(done)
            with patch("utils.can_control_session", new=AsyncMock(return_value=True)), \
                 patch.object(self.audio.c, "bookshelf_get_item_details", new=AsyncMock(return_value={})), \
                 patch.object(self.audio.c, "bookshelf_cover_bytes", new=AsyncMock(
                     return_value=(b'cover', 'image/png'))):
                await self.cog.announce_playback.callback(self.cog, ctx)
            self.assertIs(self.cog.announcement_message, message)
            self.assertTrue(ctx.followup.send.await_args.kwargs["wait"])
            ctx.response.send_message.assert_not_awaited()
            ctx.original_response.assert_not_awaited()
            if done:
                ctx.response.defer.assert_not_awaited()
            else:
                ctx.response.defer.assert_awaited_once_with(ephemeral=False)
            payload = ctx.followup.send.await_args.kwargs
            embed = payload["embed"]
            self.assertEqual(embed.image.url, 'attachment://' + payload['files'][0].filename)
            self.assertTrue(payload['files'][0].fp.closed)
            self.assertIn("Powered by", embed.footer.text)

    async def test_announcement_discards_artwork_if_playback_changes_during_fetch(self):
        self.cog.voice_state.channel = SimpleNamespace(mention='#voice', members=[])
        self.cog.bookItemID = 'initial-book'
        entered = asyncio.Event()
        release = asyncio.Event()
        created = []

        async def artwork(item):
            entered.set()
            await release.wait()
            return b'cover', 'image/png'

        def file(*args, **kwargs):
            result = discord.File(*args, **kwargs)
            created.append(result)
            return result

        ctx, _ = self.interaction()
        with patch('utils.can_control_session', new=AsyncMock(return_value=True)), \
                patch.object(self.audio.c, 'bookshelf_get_item_details', new=AsyncMock(return_value={})), \
                patch.object(self.audio.c, 'bookshelf_cover_bytes', side_effect=artwork), \
                patch('ui_components.File', side_effect=file):
            pending = asyncio.create_task(self.cog.announce_playback.callback(self.cog, ctx))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.cog.bookItemID = 'replacement-book'
                release.set()
                await asyncio.wait_for(pending, 1)
            finally:
                release.set()
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        payload = ctx.followup.send.await_args.kwargs
        self.assertTrue(payload['ephemeral'])
        self.assertNotIn('embed', payload)
        self.assertIsNone(self.cog.announcement_message)
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].fp.closed)

    async def test_refresh_discards_cover_if_playback_changes_during_fetch(self):
        self.cog.bookItemID = 'initial-book'
        entered, release = asyncio.Event(), asyncio.Event()
        created = []

        async def artwork(item):
            entered.set()
            await release.wait()
            return b'cover', 'image/png'

        def file(*args, **kwargs):
            upload = discord.File(*args, **kwargs)
            created.append(upload)
            return upload

        ctx, _ = self.interaction()
        with patch('utils.can_control_session', AsyncMock(return_value=True)), \
                patch.object(self.audio.c, 'bookshelf_get_current_chapter', AsyncMock(
                    return_value=({'title': 'Initial chapter'}, [], False, False))), \
                patch.object(self.audio.c, 'bookshelf_cover_bytes', side_effect=artwork), \
                patch('ui_components.File', side_effect=file), \
                patch.object(self.cog, 'get_current_playback_buttons') as controls:
            pending = asyncio.create_task(self.cog.refresh_play_card.callback(self.cog, ctx))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.cog.bookItemID = 'replacement-book'
                release.set()
                await asyncio.wait_for(pending, 1)
            finally:
                release.set()
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        payload = ctx.followup.send.await_args.kwargs
        self.assertTrue(payload['ephemeral'])
        self.assertNotIn('embed', payload)
        self.assertNotIn('files', payload)
        controls.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].fp.closed)

    async def test_refresh_does_not_overwrite_replacement_chapter_or_fetch_its_cover(self):
        self.cog.bookItemID = 'initial-book'

        async def chapter(item):
            self.cog.bookItemID = 'replacement-book'
            self.cog.currentChapterTitle = 'Replacement chapter'
            return {'title': 'Initial chapter'}, [], False, False

        ctx, _ = self.interaction()
        with patch('utils.can_control_session', AsyncMock(return_value=True)), \
                patch.object(self.audio.c, 'bookshelf_get_current_chapter', side_effect=chapter), \
                patch.object(self.audio.c, 'bookshelf_cover_bytes', AsyncMock(return_value=None)) as artwork:
            await self.cog.refresh_play_card.callback(self.cog, ctx)
        self.assertEqual(self.cog.currentChapterTitle, 'Replacement chapter')
        artwork.assert_not_awaited()
        self.assertNotIn('embed', ctx.followup.send.await_args.kwargs)

    async def test_refresh_produces_native_embed_and_view(self):
        ctx, _ = self.interaction()
        with patch("utils.can_control_session", new=AsyncMock(return_value=True)), \
             patch.object(self.audio.c, "bookshelf_get_current_chapter", new=AsyncMock(return_value=({"title": "New"}, [], False, False))), \
             patch.object(self.audio.c, "bookshelf_cover_bytes", new=AsyncMock(return_value=None)):
            await self.cog.refresh_play_card.callback(self.cog, ctx)
        ctx.response.defer.assert_awaited_once_with(ephemeral=True)
        kwargs = ctx.followup.send.await_args.kwargs
        self.assertIsInstance(kwargs["embed"], discord.Embed)
        self.assertIsInstance(kwargs["view"], discord.ui.View)
        self.assertTrue(kwargs["ephemeral"])
        kwargs["view"].stop()

    async def test_playback_captures_message_and_optional_cover_without_blocking_audio(self):
        for cover in ((b'cover', 'image/png'), None, OSError('Artwork unavailable')):
            with self.subTest(cover=type(cover).__name__):
                self.setUp()
                self.cog.cover_image = 'https://old.invalid/?token=synthetic-secret'
                available = isinstance(cover, tuple)
                artwork = AsyncMock(side_effect=cover) if isinstance(cover, Exception) else AsyncMock(return_value=cover)
                ctx, message = self.interaction()
                source = object()
                chapter = {"title": "Chapter", "start": 0}
                with patch("utils.can_control_session", new=AsyncMock(return_value=True)), \
                     patch.object(self.audio.c, "bookshelf_get_item_details", new=AsyncMock(return_value={})), \
                     patch.object(self.audio.c, "bookshelf_get_current_chapter", new=AsyncMock(return_value=(chapter, [chapter], False, False))), \
                     patch.object(self.audio.c, "bookshelf_cover_bytes", new=artwork), \
                     patch.object(self.audio.c, "bookshelf_auth_test", new=AsyncMock(return_value=("listener", "user", False))), \
                     patch.object(self.cog, "build_session", new=AsyncMock(return_value=(source, 0, "session", "Fixture", 100))), \
                     patch.object(self.cog, "setup_series_context", new=AsyncMock()), \
                     patch.object(self.cog, "_connect_voice", new=AsyncMock()):
                    self.cog.voice_state = None
                    await self.cog.play_audio.callback(self.cog, ctx, "book")
                ctx.response.defer.assert_awaited_once_with(ephemeral=True)
                ctx.response.send_message.assert_not_awaited()
                payload = ctx.followup.send.await_args.kwargs
                files = payload['files']
                if available:
                    self.assertEqual(len(files), 1)
                    self.assertEqual(payload['embed'].image.url, 'attachment://' + files[0].filename)
                    self.assertTrue(files[0].fp.closed)
                else:
                    self.assertEqual(files, [])
                    self.assertIsNone(payload['embed'].image.url)
                self.assertNotIn('synthetic-secret', str(payload['embed'].to_dict()))
                self.assertIs(self.cog.audio_message, message)
                self.assertTrue(ctx.followup.send.await_args.kwargs["wait"])
                self.assertIsInstance(ctx.followup.send.await_args.kwargs["view"], discord.ui.View)
                self.assertEqual(self.cog.sessionOwner, ctx.user.name)
                self.bot.voice_adapter.play.assert_called_once_with(7, source)
                activity = self.bot.change_presence.await_args.kwargs["activity"]
                self.assertIsInstance(activity, discord.Activity)
                self.assertEqual(activity.type, discord.ActivityType.listening)

    async def test_real_permissions_keep_owner_role_and_owner_only_boundaries(self):
        import utils
        ctx, _ = self.interaction()
        with patch.object(utils.settings, "PLAYBACK_ROLE", "55"), \
             patch.object(utils.settings, "OWNER_ONLY", True):
            self.assertTrue(await utils.can_control_session(ctx, self.cog))
            self.assertFalse(await utils.can_control_session(ctx, self.cog, "start"))
            ctx.user.name = "other"
            self.assertFalse(await utils.can_control_session(ctx, self.cog))
            self.assertFalse(await utils.can_control_session(ctx, self.cog, "announce"))
            ctx.user.roles = [SimpleNamespace(id=55)]
            self.assertTrue(await utils.can_control_session(ctx, self.cog))
            self.assertTrue(await utils.can_control_session(ctx, self.cog, "announce"))
            self.assertTrue(await utils.can_control_session(ctx, self.cog, "start"))
            ctx.user.roles = []
            self.bot.is_owner.return_value = True
            self.assertTrue(await utils.can_control_session(ctx, self.cog, "start"))
