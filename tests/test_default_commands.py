"""Native command registration and callbacks; no Discord or ABS connection."""
import importlib
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord import app_commands
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Scripts"))


class TestDefaultCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.none(), owner_ids={10})
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.close)
        await self.bot.load_extension("default_commands")
        self.module = importlib.import_module("default_commands")
        cover = patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(return_value=None))
        cover.start()
        self.addCleanup(cover.stop)
        self.cog = self.bot.get_cog("PrimaryCommands")
        self.response = SimpleNamespace(
            send_message=AsyncMock(), defer=AsyncMock(), is_done=Mock(return_value=False))
        self.interaction = SimpleNamespace(
            client=self.bot, user=SimpleNamespace(id=10, name="owner", accent_color=None),
            response=self.response, followup=SimpleNamespace(send=AsyncMock()))

        async def defer(**kwargs):
            self.response.is_done.return_value = True
        self.response.defer.side_effect = defer

    def command(self, name):
        return self.bot.tree.get_command(name)

    async def invoke(self, name, *args, **kwargs):
        return await self.command(name).callback(self.cog, self.interaction, *args, **kwargs)

    async def test_full_registration_options_and_unload(self):
        expected = {
            "ping", "all-library-items", "media-progress", "listening-stats",
            "listening-recap", "all-libraries", "recent-sessions", "recently-added",
            "discover", "search-book", "setup-default-commands"}
        self.assertEqual({c.name for c in self.bot.tree.get_commands()}, expected)
        for command in self.bot.tree.get_commands():
            self.assertIsInstance(command, app_commands.Command)
            self.assertIs(command.binding, self.cog)
        for name, option in [("all-library-items", "library_name"),
                             ("media-progress", "book_title"), ("search-book", "book"),
                             ("discover", "library")]:
            self.assertTrue(next(p for p in self.command(name).parameters
                                 if p.name == option).autocomplete)
        for name, option, lower, upper, default in [
                ("listening-recap", "days", 1, 3650, 30),
                ("recently-added", "count", 1, 20, 10)]:
            parameter = next(p for p in self.command(name).parameters if p.name == option)
            self.assertEqual((parameter.min_value, parameter.max_value, parameter.default),
                             (lower, upper, default))
            self.assertFalse(parameter.required)
        await self.bot.unload_extension("default_commands")
        self.assertEqual(self.bot.tree.get_commands(), [])

    async def test_existing_authority_predicates(self):
        self.assertEqual(self.command("ping").checks, [self.module.is_bot_owner])
        for name in ("all-libraries", "recent-sessions", "setup-default-commands"):
            self.assertEqual(self.command(name).checks, [self.module.ownership_check])
        with patch.object(self.bot, "is_owner", AsyncMock(return_value=False)):
            self.assertFalse(await self.command("ping").checks[0](self.interaction))
            with patch.object(self.module.settings, "OWNER_ONLY", True):
                self.assertFalse(await self.command("setup-default-commands").checks[0](self.interaction))

    async def test_library_autocompletes_filter_cap_and_empty(self):
        libraries = {f"Audio {i}": (f"id-{i}", False) for i in range(30)}
        with patch.object(self.module.c, "bookshelf_libraries", AsyncMock(return_value=libraries)):
            for handler in (self.cog.autocomplete_all_library_items,
                            self.cog.discover_library_autocomplete):
                choices = await handler(self.interaction, "aUDIO")
                self.assertEqual(len(choices), 25)
                self.assertTrue(all(isinstance(c, app_commands.Choice) for c in choices))
                self.assertEqual(choices[0].value, "id-0")
                self.assertEqual(await handler(self.interaction, "missing"), [])

    async def test_search_autocomplete_uses_existing_progress_owner(self):
        with patch.object(self.module.c, "bookshelf_title_search", AsyncMock(
                return_value=[{"title": "A book", "id": "book-id"}])) as search, \
                patch.object(self.module, "add_progress_indicators", AsyncMock(
                    return_value=([{"name": "50% A book", "value": "book-id"}], False))) as progress:
            choices = await self.cog.search_media_auto_complete(self.interaction, "A")
        search.assert_awaited_once_with("A")
        progress.assert_awaited_once()
        self.assertEqual([(c.name, c.value) for c in choices], [("50% A book", "book-id")])

    async def test_title_search_reports_timeout_without_echoing_the_query(self):
        with patch.object(self.module.c, "bookshelf_title_search", side_effect=TimeoutError("private query")), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                self.assertLogs("bot", level="ERROR") as logs:
            choices = await self.cog.search_media_auto_complete(self.interaction, "private query")
        self.assertEqual(choices, [])
        self.assertIn("TimeoutError", logs.output[0])
        self.assertNotIn("private query", str(logs.output) + stdout.getvalue())

    async def test_recent_autocomplete_retains_podcast_metadata_for_progress(self):
        session = {"bookId": "book", "mediaMetadata": {}, "displayTitle": "Title",
                   "displayAuthor": "Author", "libraryItemId": "item",
                   "mediaType": "podcast", "episodeId": "episode"}
        async def progress(choices):
            self.assertEqual(choices[0]["episode_id"], "episode")
            return choices, False
        with patch.object(self.module.c, "bookshelf_listening_stats", AsyncMock(
                return_value=("", {"recentSessions": [session, session]}))), \
                patch.object(self.module, "add_progress_indicators", side_effect=progress):
            choices = await self.cog.search_media_auto_complete(self.interaction, "")
        self.assertEqual([(c.name, c.value) for c in choices], [("Title | Author", "item")])

    async def test_all_items_selected_library_shared_paginator(self):
        with patch.object(self.module.c, "bookshelf_all_library_items", AsyncMock(
                return_value=[{"title": "Title", "author": "Author"}])) as items:
            await self.invoke("all-library-items", "selected-id")
        items.assert_awaited_once_with("selected-id")
        kwargs = self.interaction.followup.send.await_args.kwargs
        self.assertIsInstance(kwargs["view"], self.module.PaginationView)
        self.assertIn("Title: Title", kwargs["embed"].description)
        self.assertEqual(kwargs["view"].author_id, 10)
        kwargs["view"].stop()
        self.response.send_message.assert_not_awaited()

    async def test_recap_invalid_date_uses_followup_without_api(self):
        with patch.object(self.module.c, "get_custom_listening_stats", AsyncMock()) as stats:
            await self.invoke("listening-recap", start_date="invalid")
        stats.assert_not_awaited()
        self.assertTrue(self.interaction.followup.send.await_args.kwargs["ephemeral"])

    async def test_recap_explicit_date_range_and_native_footer(self):
        from datetime import datetime
        stats = {"timeframe": {}, "timeFormatted": {"display": "1h"}, "daysListened": 1}
        with patch.object(self.module.c, "get_custom_listening_stats", AsyncMock(
                return_value=stats)) as get_stats:
            await self.invoke("listening-recap", start_date="2026-01-01", end_date="2026-01-02")
        get_stats.assert_awaited_once_with(
            start_time_ms=int(datetime(2026, 1, 1).timestamp() * 1000),
            end_time_ms=int(datetime(2026, 1, 2, 23, 59, 59, 999000).timestamp() * 1000))
        embed = self.interaction.followup.send.await_args.kwargs["embed"]
        self.assertIsInstance(embed, discord.Embed)
        self.assertIn("Listening Recap", embed.footer.text)

    async def test_recently_added_count_and_sort_shared_view(self):
        items = [{"id": str(i), "title": f"Title {i}", "author": "Author",
                  "addedTime": i * 1000} for i in range(1, 4)]
        with patch.object(self.module.c, "bookshelf_libraries", AsyncMock(
                return_value={"Audio": ("library", False)})), \
                patch.object(self.module.c, "bookshelf_all_library_items", AsyncMock(
                    return_value=items)) as get_items, \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(return_value=None)) as covers:
            await self.invoke("recently-added", count=2)
            covers.assert_awaited_once_with("3")
            selected = self.interaction.followup.send.await_args.kwargs["view"]
            await selected.files_for_page(1, selected.pages[1].copy())
            self.assertEqual([call.args[0] for call in covers.await_args_list], ["3", "2"])
        get_items.assert_awaited_once_with("library", params="sort=addedAt&desc=1&limit=20")
        view = self.interaction.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(view, self.module.PaginationView)
        self.assertEqual([p.title for p in view.pages], ["1. Title 3", "2. Title 2"])
        view.stop()

    async def test_discover_rejects_invalid_selected_library(self):
        with patch.object(self.module.c, "bookshelf_libraries", AsyncMock(
                return_value={"Audio": ("valid", False)})), \
                patch.object(self.module.c, "bookshelf_all_library_items", AsyncMock()) as items:
            await self.invoke("discover", library="invalid")
        items.assert_not_awaited()
        self.assertEqual(self.interaction.followup.send.await_args.args[0], "Invalid library selected.")

    async def test_discovery_action_uses_displayed_embed_not_message(self):
        playback = SimpleNamespace(_play_audio_core=AsyncMock())
        displayed = discord.Embed(title="Displayed", url="https://abs.example/item/displayed-id")
        self.interaction.message = SimpleNamespace(
            embeds=[discord.Embed(url="https://abs.example/item/wrong-id")])
        with patch.object(self.module, "get_extension_instance", return_value=playback):
            await self.cog.callback_interaction_discover(self.interaction, displayed)
        playback._play_audio_core.assert_awaited_once_with(self.interaction, book="displayed-id")

    async def test_discover_selected_library_genre_and_shared_action(self):
        items = [{"id": str(i), "title": f"Book {i}", "author": "Author"} for i in range(3)]
        with patch.object(self.module.c, "bookshelf_libraries", AsyncMock(
                return_value={"Audio": ("selected", False), "Other": ("other", False)})), \
                patch.object(self.module.c, "bookshelf_all_library_items", AsyncMock(
                    return_value=items)) as get_items, \
                patch.object(self.module.c, "bookshelf_get_item_details", AsyncMock(
                    return_value={"genres": "Fantasy", "duration": 3600})), \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(return_value=None)) as covers:
            await self.invoke("discover", library="selected", genre="fantasy")
            covers.assert_awaited_once()
            selected = self.interaction.followup.send.await_args.kwargs["view"]
            self.assertEqual(covers.await_args.args[0], selected.pages[0].url.rsplit("/", 1)[-1])
            await selected.files_for_page(1, selected.pages[1].copy())
            self.assertEqual(covers.await_args.args[0], selected.pages[1].url.rsplit("/", 1)[-1])
        get_items.assert_awaited_once_with("selected")
        view = self.interaction.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(view, self.module.PaginationView)
        self.assertEqual(len(view.pages), 3)
        self.assertEqual(view.action, self.cog.callback_interaction_discover)
        self.assertEqual({p.url.rsplit("/", 1)[-1] for p in view.pages}, {"0", "1", "2"})
        self.assertEqual(view.timeout, 300)
        view.stop()

    async def test_recent_sessions_uses_shared_view_with_native_artwork(self):
        session = ("Title: Book\nAuthor: Author\nDuration: 1h\nID: item\n"
                   "Count: 2\nAggregate: 2h")
        with patch.object(self.module.c, "bookshelf_listening_stats", AsyncMock(
                return_value=(session, {}))), \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(
                    return_value=(b"cover", "image/png"))) as covers, \
                patch.dict("os.environ", {"OPT_IMAGE_URL": "https://abs.example"}):
            await self.invoke("recent-sessions")
        kwargs = self.interaction.followup.send.await_args.kwargs
        self.assertIsInstance(kwargs["view"], self.module.PaginationView)
        self.assertEqual(kwargs["embed"].url, "https://abs.example/item/item")
        covers.assert_awaited_once_with("item")
        self.assertEqual(kwargs["embed"].image.url, "attachment://cover.png")
        self.assertEqual(kwargs["files"][0].filename, "cover.png")
        kwargs["view"].stop()

    async def test_search_details_retains_dates_duration_metadata(self):
        details = {"title": "Book", "author": "Author", "series": "Series",
                   "narrator": "Narrator", "duration": 7200, "publisher": "Publisher",
                   "publishedYear": "2025", "genres": "Fantasy", "language": "en",
                   "addedDate": "2026-01-02T03:04:05Z"}
        with patch.object(self.module.c, "bookshelf_get_item_details", AsyncMock(
                return_value=details)) as get_details, \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(
                    return_value=(b"cover", "image/png"))) as covers:
            await self.invoke("search-book", "item")
        get_details.assert_awaited_once_with("item")
        covers.assert_awaited_once_with("item")
        self.response.defer.assert_awaited_once()
        kwargs = self.interaction.followup.send.await_args.kwargs
        embed = kwargs["embed"]
        self.assertIsInstance(embed, discord.Embed)
        fields = {f.name: f.value for f in embed.fields}
        self.assertEqual(fields["Author(s)"], "Author")
        self.assertIn("2026-01-02", fields["Release Information"])
        self.assertIn("2.0 Hours", fields["Additional Information"])
        self.assertEqual(embed.image.url, "attachment://cover.png")
        self.assertEqual(kwargs["files"][0].filename, "cover.png")
        self.assertTrue(kwargs["files"][0].fp.closed)

    async def test_single_cover_failure_keeps_text_and_deferred_response(self):
        embed = discord.Embed(title="Text survives")
        with patch.object(self.module, "cover_files", AsyncMock(side_effect=OSError("cover unavailable"))):
            await self.module.send_cover(self.interaction, "item", embed, ephemeral=True)
        self.response.defer.assert_awaited_once_with(ephemeral=True)
        kwargs = self.interaction.followup.send.await_args.kwargs
        self.assertEqual(kwargs["embed"].title, "Text survives")
        self.assertEqual(kwargs["files"], [])

    async def test_progress_cover_uses_selected_item_and_native_upload(self):
        with patch.object(self.module.c, "bookshelf_item_progress", AsyncMock(return_value={"title": "Selected"})), \
                patch.object(self.module.c, "bookshelf_get_current_chapter", AsyncMock(
                    return_value=({}, [], False, False))), \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(
                    return_value=(b"cover", "image/png"))) as covers:
            await self.invoke("media-progress", "selected-id")
        covers.assert_awaited_once_with("selected-id")
        kwargs = self.interaction.followup.send.await_args.kwargs
        self.assertEqual(kwargs["embed"].title, "Selected")
        self.assertEqual(kwargs["embed"].image.url, "attachment://cover.png")
        self.assertTrue(kwargs["files"][0].fp.closed)

    async def test_recently_added_single_cover_is_owned_until_upload(self):
        with patch.object(self.module.c, "bookshelf_libraries", AsyncMock(
                return_value={"Audio": ("library", False)})), \
                patch.object(self.module.c, "bookshelf_all_library_items", AsyncMock(
                    return_value=[{"id": "only", "title": "Only"}])), \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(
                    return_value=(b"cover", "image/png"))) as covers:
            await self.invoke("recently-added", count=1)
        covers.assert_awaited_once_with("only")
        kwargs = self.interaction.followup.send.await_args.kwargs
        self.assertEqual(kwargs["embed"].image.url, "attachment://cover.png")
        self.assertTrue(kwargs["files"][0].fp.closed)

    async def test_recap_top_book_uses_native_thumbnail(self):
        stats = {"topBooks": [{"id": "top", "title": "Top"}]}
        with patch.object(self.module.c, "get_custom_listening_stats", AsyncMock(return_value=stats)), \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(
                    return_value=(b"cover", "image/png"))) as covers:
            await self.invoke("listening-recap")
        covers.assert_awaited_once_with("top")
        kwargs = self.interaction.followup.send.await_args.kwargs
        self.assertEqual(kwargs["embed"].thumbnail.url, "attachment://cover.png")
        self.assertTrue(kwargs["files"][0].fp.closed)

    async def test_discover_fallback_retains_selected_action_and_lazy_cover(self):
        items = [{"id": "first", "title": "First"}, {"id": "second", "title": "Second"}]
        with patch.object(self.module.c, "bookshelf_libraries", AsyncMock(
                return_value={"Audio": ("library", False)})), \
                patch.object(self.module.c, "bookshelf_all_library_items", AsyncMock(return_value=items)), \
                patch.object(self.module.c, "bookshelf_get_item_details", AsyncMock(side_effect=OSError("details"))), \
                patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(return_value=None)) as covers:
            await self.invoke("discover", library="library")
        view = self.interaction.followup.send.await_args.kwargs["view"]
        try:
            covers.assert_awaited_once()
            displayed_id = view.pages[0].url.rsplit("/", 1)[-1]
            self.assertIn(displayed_id, {"first", "second"})
            self.assertEqual(covers.await_args.args[0], displayed_id)
            playback = SimpleNamespace(_play_audio_core=AsyncMock())
            with patch.object(self.module, "get_extension_instance", return_value=playback):
                await view.action(self.interaction, view.pages[0])
            playback._play_audio_core.assert_awaited_once_with(self.interaction, book=displayed_id)
        finally:
            view.stop()

    async def test_page_cover_uploads_are_fresh_and_token_free(self):
        provider = self.module.page_covers(["first", "second"])
        first = discord.Embed(title="First")
        second = first.copy()
        with patch.object(self.module.c, "bookshelf_cover_bytes", AsyncMock(
                return_value=(b"synthetic-token", "image/png"))) as covers:
            uploads = await provider(0, first)
            repeated = await provider(0, second)
        try:
            self.assertEqual([call.args[0] for call in covers.await_args_list], ["first", "first"])
            self.assertIsNot(uploads[0], repeated[0])
            self.assertNotIn("synthetic-token", str(first.to_dict()))
            self.assertNotIn("synthetic-token", uploads[0].filename)
        finally:
            for file in uploads + repeated:
                file.close()
                file.fp.close()

    async def test_single_cover_upload_failure_closes_owned_stream(self):
        from io import BytesIO
        file = discord.File(BytesIO(b"cover"), filename="cover.png")
        self.interaction.followup.send.side_effect = OSError("upload unavailable")
        with patch.object(self.module, "cover_files", AsyncMock(return_value=[file])):
            with self.assertRaises(OSError):
                await self.module.send_cover(self.interaction, "item", discord.Embed())
        self.assertTrue(file.fp.closed)

    async def test_page_cover_failure_keeps_text_without_prefetch(self):
        provider = self.module.page_covers(["first", "second"])
        page = discord.Embed(title="Second")
        with patch("ui_components.cover_files", AsyncMock(side_effect=OSError("unavailable"))) as covers:
            self.assertEqual(await provider(1, page), [])
        covers.assert_awaited_once_with("second", page)
        self.assertEqual(page.title, "Second")

    async def test_ephemeral_setup_query_and_toggle(self):
        await self.invoke("setup-default-commands")
        self.assertTrue(self.response.send_message.await_args.kwargs["ephemeral"])
        await self.invoke("setup-default-commands", ephemeral_output=not self.cog.ephemeral_output)
        self.assertIn("Operation successful", self.response.send_message.await_args.args[0])
