"""Offline native extension registration and owned playback View routing."""
import asyncio
import importlib
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord import app_commands
from discord.ext import commands, tasks

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Scripts"))

ROUTES = {
    "pause_audio_button": "callback_pause_button",
    "play_audio_button": "callback_play_button",
    "repeat_button": "callback_repeat_button",
    "next_chapter_button": "callback_next_chapter_button",
    "previous_chapter_button": "callback_previous_chapter_button",
    "stop_audio_button": "callback_stop_button",
    "next_book_button": "callback_next_book_button",
    "previous_book_button": "callback_previous_book_button",
    "toggle_series_auto_button": "callback_toggle_series_auto_button",
    "next_episode_button": "callback_next_episode_button",
    "previous_episode_button": "callback_previous_episode_button",
    "toggle_podcast_auto_button": "callback_toggle_podcast_auto_button",
    "series_select_menu": "series_select_callback",
    "episode_select_menu": "episode_select_callback",
    "volume_up_button": "callback_volume_up_button",
    "volume_down_button": "callback_volume_down_button",
    "forward_button": "callback_forward_button",
    "rewind_button": "callback_rewind_button",
    "forward_button_large": "callback_forward_button_large",
    "rewind_button_large": "callback_rewind_button_large",
}


class AudioRegistration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.none(),
                                owner_ids={10})
        self.bot.voice_adapter = SimpleNamespace(voice_clients={})
        await self.bot.__aenter__()
        # Loading the real extension may register locally, but must never start work.
        with patch.object(self.bot, "wait_until_ready", new=AsyncMock()) as ready:
            await self.bot.load_extension("audio")
            ready.assert_not_awaited()
        self.audio = importlib.import_module("audio")
        self.cog = self.bot.get_cog("AudioPlayBack")

    async def asyncTearDown(self):
        if "audio" in self.bot.extensions:
            await self.bot.unload_extension("audio")
        await self.bot.close()

    async def test_native_registration_and_option_extent(self):
        expected = {"play": ["book", "startover", "episode"], "pause": [],
                    "resume": [], "change-chapter": ["option"], "volume": ["volume"],
                    "stop": [], "close-all-sessions": ["max_items"], "refresh": [],
                    "toggle-series-autoplay": [], "toggle-podcast-autoplay": [],
                    "series-info": [], "announce": []}
        registered = self.bot.tree.get_commands()
        self.assertEqual({c.qualified_name for c in registered}, set(expected))
        for command in registered:
            self.assertIsInstance(command, app_commands.Command)
            self.assertEqual([p.name for p in command.parameters], expected[command.name])
        play = self.bot.tree.get_command("play")
        book, startover, episode = play.parameters
        self.assertTrue(book.required)
        self.assertTrue(book.autocomplete)
        self.assertEqual(startover.default, False)
        self.assertEqual(episode.default, 1)
        self.assertEqual(episode.min_value, 1)
        self.assertIsNone(episode.max_value)
        volume = self.bot.tree.get_command("volume").parameters[0]
        self.assertEqual(volume.default, -1)
        self.assertIsNone(volume.min_value)
        self.assertIsNone(volume.max_value)
        self.assertEqual(self.bot.tree.get_command("close-all-sessions").parameters[0].default, 50)
        self.assertTrue(self.bot.tree.get_command("change-chapter").parameters[0].autocomplete)
        self.assertEqual(sum(p.autocomplete for c in registered for p in c.parameters), 2)
        for name in ("play", "pause", "resume", "change-chapter", "volume", "stop",
                     "close-all-sessions"):
            self.assertTrue(self.bot.tree.get_command(name).guild_only)
        for loop in (self.cog.session_update, self.cog.auto_kill_session):
            self.assertIsInstance(loop, tasks.Loop)
            self.assertFalse(loop.is_running())
            self.assertIsNone(loop.get_task())

    async def test_real_view_routes_every_control_without_changing_layout(self):
        interaction = SimpleNamespace(data={"values": ["1"]})
        handlers = {name: AsyncMock() for name in ROUTES.values()}
        seen = set()
        with patch.multiple(self.cog, **handlers):
            for podcast, chapters, series, state in (
                    (False, True, True, "playing"), (False, False, True, "paused"),
                    (True, False, False, "playing")):
                self.cog.isPodcast = podcast
                self.cog.currentChapter = {"id": 1} if chapters else None
                self.cog.chapterArray = [{"id": 1}, {"id": 2}] if chapters else []
                self.cog.currentSeries = {"id": "series"} if series else None
                self.cog.seriesList = ["a", "b"] if series else []
                self.cog.play_state = state
                options = [discord.SelectOption(label="One", value="1")]
                with patch.object(self.cog, "_create_episode_options", return_value=options), \
                     patch.object(self.cog, "_create_series_options", return_value=options):
                    view = self.cog.get_current_playback_buttons()
                self.assertIsInstance(view, discord.ui.View)
                for child in view.children:
                    seen.add(child.custom_id)
                    self.assertIn(child.row, range(5))
                    self.assertIs(child.callback, handlers[ROUTES[child.custom_id]])
                    await child.callback(interaction)
                    child.callback.assert_awaited_with(interaction)
                view.stop()
        self.assertEqual(seen, set(ROUTES))
        self.assertEqual(sum("select_menu" in name for name in seen), 2)
        self.assertEqual(len(seen) - 2, 18)

    async def test_select_passes_native_values_to_existing_owner(self):
        interaction = SimpleNamespace(data={"values": ["1"]})
        with patch.object(self.cog, "handle_media_selection", new=AsyncMock()) as handler:
            await self.cog.series_select_callback(interaction)
            handler.assert_awaited_with(interaction, media_type="series")
            await self.cog.episode_select_callback(interaction)
            handler.assert_awaited_with(interaction, media_type="episode")

    async def test_play_search_reports_failure_and_keeps_available_choices(self):
        with patch.object(self.audio.c, "bookshelf_libraries", side_effect=TimeoutError("private query")), \
                self.assertLogs("bot", level="ERROR") as logs:
            choices = await self.cog.search_media_auto_complete(SimpleNamespace(), "random")
        self.assertEqual([choice.value for choice in choices], ["random"])
        self.assertIn("TimeoutError", logs.output[0])
        self.assertNotIn("private query", str(logs.output))

    async def test_play_search_keeps_results_from_other_libraries_after_http_error(self):
        libraries = {"A": ("a", True), "B": ("b", True)}
        item = {"id": "book-id", "media": {"metadata": {"title": "Example"}}}
        responses = [SimpleNamespace(status_code=503),
                     SimpleNamespace(status_code=200, json=lambda: {"book": [{"libraryItem": item}]})]
        with patch.object(self.audio.c, "bookshelf_libraries", return_value=libraries), \
                patch.object(self.audio.c, "bookshelf_conn", side_effect=responses), \
                patch.object(self.audio.c, "bookshelf_item_progress", return_value={}), \
                self.assertLogs("bot", level="INFO") as logs:
            choices = await self.cog.search_media_auto_complete(SimpleNamespace(), "private query")
        self.assertEqual([choice.value for choice in choices], ["book-id"])
        self.assertTrue(any(record.levelname == "WARNING" and "503" in record.getMessage()
                            for record in logs.records))
        self.assertNotIn("private query", str(logs.output))

    async def test_chapter_autocomplete_returns_native_choices(self):
        choices = await self.cog.chapter_option_autocomplete(
            SimpleNamespace(), "")
        self.assertEqual([choice.value for choice in choices], ["next", "previous"])
        self.assertTrue(all(isinstance(choice, app_commands.Choice) for choice in choices))

    async def test_command_guard_still_denies_unauthorized_control(self):
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        with patch("utils.can_control_session", new=AsyncMock(return_value=False)):
            command = self.bot.tree.get_command("pause")
            await command.callback(self.cog, interaction)
        interaction.response.send_message.assert_awaited_once()

    async def test_unload_cancels_and_joins_owned_loops(self):
        entered = [asyncio.Event(), asyncio.Event()]
        async def waiting(cog, index):
            entered[index].set()
            await asyncio.Event().wait()
        self.cog.session_update.coro = waiting
        self.cog.auto_kill_session.coro = waiting
        self.cog.auto_kill_session.change_interval(seconds=0.001)
        self.cog.session_update.start(0)
        self.cog.auto_kill_session.start(1)
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), 1)
        owned = [self.cog.session_update.get_task(), self.cog.auto_kill_session.get_task()]
        generation = self.cog._playback_generation
        await self.bot.unload_extension("audio")
        self.assertEqual(self.cog._playback_generation, generation + 1)
        self.assertTrue(all(task.done() and task.cancelled() for task in owned))
        self.assertEqual(self.bot.tree.get_commands(), [])


if __name__ == "__main__":
    unittest.main()
