import asyncio
import os
import shlex

import pytz
from discord import app_commands, Embed, Activity, ActivityType, SelectOption
from discord.ext import commands, tasks

import discord

import bookshelfAPI as c
import settings as s
from settings import TIMEZONE
from ui_components import cover_attachments, get_playback_view, create_playback_embed
from utils import ownership_check, is_bot_owner, check_session_control, can_control_session, add_progress_indicators

import logging
from datetime import datetime, timedelta
from dotenv import load_dotenv
import random

load_dotenv()

# Logger Config
logger = logging.getLogger("bot")

# Update Frequency for session sync
updateFrequency = s.UPDATES

# Default only owner can use this bot
ownership = s.OWNER_ONLY

# Timezone
timeZone = pytz.timezone(TIMEZONE)


def time_converter(time_sec: int) -> str:
    """
    :param time_sec:
    :return: a formatted string w/ time_sec + time_format(H,M,S)
    """
    hours = int(time_sec // 3600)
    minutes = int((time_sec % 3600) // 60)
    seconds = int(time_sec % 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


class AudioPlayBack(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.client = bot
        self.voice_adapter = bot.voice_adapter
        self.voice_state = None
        # ABS Variables
        self.cover_image = ''
        self.bookItemID = ''
        self.bookTitle = ''
        self.bookDuration = None
        self.bookFinished = False
        # User Variables
        self.username = ''
        self.user_type = ''
        self.current_channel = None
        self.active_guild_id = None
        # Session Variables
        self.sessionID = ''
        self.currentTime = 0.0
        self.nextTime = None
        self.activeSessions = 0
        self.stream_started = False
        self.sessionOwner = None
        self.announcement_message = None
        self._announcement_cover_selection = None
        self.repeat_enabled = False
        self.needs_restart = False
        # Audio Variables
        self.audio_source = None          # discord.PCMVolumeTransformer
        self.audioTracks = []
        self.currentTrackIndex = 0
        self._playback_generation = 0
        self._pause_generation = 0
        self._advancing_track = False
        self._bot_loop = None
        self.active_guild_id = None       # already exists, keep it
        self.context_voice_channel = None
        self.current_playback_time = 0
        self.audio_context = None
        self.bitrate = 128000
        self.volume = 0.5
        self.placeholder = None
        self.playbackSpeed = 1.0
        self.updateFreqMulti = updateFrequency * self.playbackSpeed
        self.play_state = 'stopped'
        self.audio_message = None
        self.needs_encoder = True
        # Chapter Variables
        self.currentChapter = None
        self.chapterArray = None
        self.currentChapterTitle = ''
        self.newChapterTitle = ''
        self.found_next_chapter = False
        # Series Variables
        self.currentSeries = None  # Series metadata
        self.seriesAutoplay = True  # Auto-progression for book series
        self.seriesList = []  # List of book IDs in series order
        self.seriesIndex = None  # Current position in series
        self.previousBookID = None
        self.previousBookTime = None
        self.isLastBookInSeries = False
        self.isFirstBookInSeries = False
        self.seriesBookCache = {}
        # Podcast Variables
        self.isPodcast = False
        self.podcastAutoplay = True  # Auto-progression for podcast episodes
        self.podcastEpisodes = []
        self.currentEpisodeIndex = None
        self.totalEpisodes = 0
        self.isFirstEpisode = False
        self.isLastEpisode = False
        self.currentEpisodeTitle = ''

    async def _connect_voice(self, guild_id, channel):
        """Connect through the existing transport and retain its native client."""
        self.voice_adapter.connect(guild_id, channel.id)
        if not await self.voice_adapter.wait_connected(guild_id, timeout=10.0):
            raise RuntimeError("Timed out waiting for voice connection")
        voice = self.voice_adapter.voice_clients.get(guild_id)
        if voice is None or not voice.is_connected():
            raise RuntimeError("Voice transport did not provide a connected client")
        connected_channel = voice.channel
        if connected_channel is None or connected_channel.id != channel.id:
            raise RuntimeError("Voice transport did not join the requested channel")
        self.active_guild_id = guild_id
        self.voice_state = voice
        return voice

    # Tasks ---------------------------------

    @staticmethod
    def _select_audio_track(tracks, global_time):
        return c.select_audio_track(tracks, global_time)

    def _make_track_end_callback(self, generation: int):
        """Return a thread-safe callback that advances multi-file books on track EOF."""
        def _on_end(err):
            if err:
                logger.error(f"Audio track playback ended with error: {err}")
                return
            if generation != self._playback_generation or self.play_state != 'playing':
                return
            tracks = getattr(self, 'audioTracks', []) or []
            if (self.currentTrackIndex or 0) + 1 >= len(tracks):
                return
            loop = getattr(self, '_bot_loop', None)
            if loop and not loop.is_closed():
                loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self._advance_to_next_track(expected_generation=generation))
                )
        return _on_end

    def _build_track_audio(self, track, global_time):
        track_start = float(track.get('startOffset') or 0)
        track_duration = float(track.get('duration') or 0)
        local_offset = max(float(global_time or 0) - track_start, 0.0)
        if track_duration > 0:
            # Never seek exactly to EOF; FFmpeg would produce no audio.
            local_offset = min(local_offset, max(track_duration - 0.5, 0.0))

        track_url = track['url']
        before_parts = []
        if isinstance(track_url, str) and track_url.startswith(('http://', 'https://')):
            before_parts.append("-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5")
            if track_url.startswith('https://'):
                # FFmpeg builds differ in whether they verify certificates by default.
                before_parts.append("-tls_verify 1")
                ca_file = c._validated_bookshelf_ca_file()
                if ca_file:
                    before_parts.append(f"-ca_file {shlex.quote(ca_file)}")
        before_parts.append("-re")
        if local_offset > 0:
            before_parts.append(f"-ss {local_offset}")

        ffmpeg_audio = discord.FFmpegPCMAudio(
            track_url,
            before_options=" ".join(before_parts),
            options=""
        )
        audio = discord.PCMVolumeTransformer(ffmpeg_audio, volume=self.volume)

        self._playback_generation += 1
        generation = self._playback_generation
        if len(getattr(self, 'audioTracks', []) or []) > 1:
            audio._on_end = self._make_track_end_callback(generation)
        return audio

    async def _advance_to_next_track(self, expected_generation=None):
        """Start the next Audiobookshelf track after the current file ends."""
        if self._advancing_track:
            return False
        if expected_generation is not None and expected_generation != self._playback_generation:
            return False
        if self.play_state != 'playing':
            return False

        tracks = getattr(self, 'audioTracks', []) or []
        next_index = (self.currentTrackIndex or 0) + 1
        if next_index >= len(tracks):
            return False

        self._advancing_track = True
        try:
            track = tracks[next_index]
            track_start = float(track.get('startOffset') or 0)
            logger.info(
                f"Advancing to audio track {next_index + 1}/{len(tracks)} "
                f"(server index {track.get('index')}) at {track_start}s"
            )
            old_audio = getattr(self, 'audioObj', None)
            audio = self._build_track_audio(track, track_start)
            self.audioObj = audio
            self.currentTrackIndex = next_index
            self.currentTime = track_start
            self.nextTime = track_start
            self.stream_started = False

            if getattr(self, 'voice_state', None):
                self.voice_adapter.play(self.active_guild_id, audio)
            elif self.active_guild_id:
                self.voice_adapter.play(self.active_guild_id, audio)
            else:
                logger.error("Cannot advance track - no active voice connection")
                return False

            if old_audio is not None and old_audio is not audio:
                try:
                    old_audio.cleanup()
                except Exception as cleanup_err:
                    logger.debug(f"Error cleaning up previous track audio: {cleanup_err}")
            return True
        finally:
            self._advancing_track = False

    async def build_session(self, item_id: str, start_time: float = None, force_restart: bool = False,
                            episode_index: int = 0, episodes=None):
        """
        Unified method to build audio session for any playback scenario.
    
        Parameters:
        - item_id: The library item ID to build session for
        - start_time: Optional time to start from (if None, uses server's current time)
        - force_restart: If True, starts from beginning regardless of server progress
        - episodes: Feed snapshot used to select the episode
        - episode_index: For podcasts, which episode to play (0 = newest)
    
        Returns:
        - Tuple: (audio_object, current_time, session_id, book_title, book_duration)
        """
        try:
            # Handle force restart by resetting server progress first
            if force_restart:
                try:
                    # First, check if this is a podcast by getting item details
                    item_details = await c.bookshelf_get_item_details(item_id)
                    media_type = item_details.get('mediaType', 'book')

                    if media_type == 'podcast':
                        # For podcasts, we need to get the episode list to find the episode ID
                        if episodes is None:
                            episodes = await c.bookshelf_get_podcast_episodes(item_id)
                        episode_id = None
                        if episodes and 0 <= episode_index < len(episodes):
                            episode_id = episodes[episode_index].get('id')
                        if episode_id:
                            await c.bookshelf_mark_book_unfinished(item_id, episode_id)
                            logger.info(f"Reset server progress for podcast episode {episode_id}")
                        else:
                            logger.warning(
                                f"Could not determine episode ID for podcast restart, skipping unfinished marking")
                    else:
                        # For books, no episode ID needed
                        await c.bookshelf_mark_book_unfinished(item_id)
                        logger.info("Reset server progress to beginning for book restart")

                except Exception as e:
                    logger.warning(f"Failed to reset server progress for restart: {e}")

            # Get fresh audio object and session
            result = await c.bookshelf_audio_obj(item_id, episode_index, episodes)
            if not result:
                raise Exception("Failed to get audio object")

            if len(result) == 7:  # Podcast with episode info
                audio_tracks, server_current_time, session_id, book_title, book_duration, episode_id, episode_info = result
                self.episodeInfo = episode_info
                self.episodeId = episode_id
            else:
                # Book
                audio_tracks, server_current_time, session_id, book_title, book_duration, episode_id = result
                self.episodeInfo = None
                self.episodeId = None

            # Determine actual start time
            if force_restart:
                actual_start_time = 0.0
                logger.info("Force restart enabled - starting from beginning")
            elif start_time is not None:
                actual_start_time = start_time
                logger.info(f"Using provided start time: {actual_start_time}")
            else:
                actual_start_time = server_current_time

                # Log meaningful information about the resume position
                if server_current_time > 0:
                    formatted_time = time_converter(int(server_current_time))
                    logger.info(f"Respecting server progress - resuming at: {formatted_time} ({actual_start_time}s)")
                else:
                    logger.info("Starting from beginning - no previous progress found")

            if s.FFMPEG_DEBUG:
                # Create ffmpeg logs directory in appdata
                ffmpeg_log_dir = os.path.join("db", "ffmpeg")
                os.makedirs(ffmpeg_log_dir, exist_ok=True)

                # Set FFmpeg report environment variable. level=24 for warning. 32 for info. 48 for debug.
                os.environ["FFREPORT"] = f"file={ffmpeg_log_dir}/ffmpeg-%t.log:level=32"

            # Reset stream detection for each new session
            self.stream_started = False
            try:
                self._bot_loop = asyncio.get_running_loop()
            except RuntimeError:
                self._bot_loop = None

            # Build discord.py audio object for the track containing the
            # global start time. FFmpeg seeks within that file only.
            preserved_vol = self.volume if hasattr(self, 'volume') and self.volume is not None else 0.5
            self.volume = preserved_vol
            self.audioTracks = audio_tracks
            track_position, selected_track, track_offset = self._select_audio_track(audio_tracks, actual_start_time)
            if selected_track is None:
                raise Exception("No playable audio track for start time")
            self.currentTrackIndex = track_position
            logger.info(
                f"Selected audio track {track_position + 1}/{len(audio_tracks)} "
                f"(server index {selected_track.get('index')}, title {selected_track.get('title', '')!r}, "
                f"duration {selected_track.get('duration')}s) at local offset {track_offset}s"
            )
            audio = self._build_track_audio(selected_track, actual_start_time)

            # Update instance variables
            self.sessionID = session_id
            self.bookItemID = item_id
            self.bookTitle = book_title
            self.bookDuration = book_duration
            self.currentTime = actual_start_time
            self.audioObj = audio

            # If we're seeking to a specific time, set nextTime for session sync
            if start_time is not None:
                self.nextTime = actual_start_time

            logger.info(f"Built session for '{book_title}' starting at {actual_start_time}s")

            return audio, actual_start_time, session_id, book_title, book_duration

        except Exception as e:
            logger.error(f"Error building session for item {item_id}: {e}")
            raise

    @tasks.loop(seconds=updateFrequency)
    async def session_update(self):
        # Check for restart flag
        if self.needs_restart:
            self.needs_restart = False

            restart_success = await self.restart_media_from_beginning()
            if restart_success and self.voice_state:
                try:
                    self.voice_state.stop()
                    self.voice_adapter.play(self.active_guild_id, self.audioObj)
                    # Task continues running normally
                except Exception as e:
                    logger.error(f"Error starting playback after restart: {e}")
                    await self.cleanup_session("restart failed")
            else:
                logger.error("Restart failed - cleaning up session")
                await self.cleanup_session("restart failed")

            return  # Exit this iteration, but task keeps running

        # A player can remain active while Discord reconnects.
        vc = self.voice_adapter.voice_clients.get(self.active_guild_id)
        if not vc or not vc.is_connected():
            return

        if not self.stream_started:
            if vc.is_playing():
                self.stream_started = True
                logger.info("🎵 Playback confirmed (discord.py)")
            else:
                logger.info("Waiting for playback to begin...")
                return

        # A multi-file book ends one FFmpeg source per Audiobookshelf track.
        # Advance before syncing so server progress does not keep moving while
        # Discord is silent between files.
        if self.play_state == 'playing' and not vc.is_playing() and not vc.is_paused():
            if await self._advance_to_next_track():
                return
            if self.bookDuration and self.currentTime < self.bookDuration - 1:
                logger.warning("Audio source ended before the book finished; not advancing server progress")
                return

        logger.debug(f"Initializing Session Sync, current refresh rate set to: {updateFrequency} seconds")
        try:
            self.current_playback_time = self.current_playback_time + updateFrequency
            formatted_time = time_converter(self.current_playback_time)

            # Try to update the session
            try:
                updatedTime, duration, serverCurrentTime, finished_book = await c.bookshelf_session_update(
                    item_id=self.bookItemID,
                    session_id=self.sessionID,
                    current_time=updateFrequency,
                    next_time=self.nextTime,
                    episode_id=getattr(self, 'episodeId', None))

                self.currentTime = updatedTime
                self.nextTime = None

                logger.info(f"Session sync successful: {updatedTime} | Duration: {duration} | "
                            f"Current Playback Time: {formatted_time} | session ID: {self.sessionID}")

                # If ABS marked it finished, check if we should let it finish naturally
                if finished_book:
                    time_remaining = duration - updatedTime if duration > 0 else 0

                    if time_remaining <= 30.0:
                        if time_remaining <= 0:
                            # Book has truly reached the end
                            if self.repeat_enabled:
                                logger.info("Book completed with repeat enabled - triggering restart")
                                self.needs_restart = True
                                return  # Let the restart logic handle it


                            elif self.podcastAutoplay and self.isPodcast and not self.isLastEpisode:
                                logger.info("Episode completed - moving to next episode")

                                # Move to next episode
                                success = await self.move_to_podcast_episode(relative_move=1)
                                if success:
                                    logger.info("Successfully moved to next episode")
                                    return  # Continue with the new episode
                                else:
                                    logger.error("Failed to move to next episode")
                                    await self.cleanup_session("episode progression failed")
                                    return

                            elif self.seriesAutoplay and self.currentSeries and not self.isLastBookInSeries:
                                logger.info("Book completed - moving to next book in series")

                                # Store current book as previous
                                self.previousBookID = self.bookItemID
                                self.previousBookTime = self.currentTime

                                # Move to next book
                                success = await self.move_to_series_book("next")
                                if success:
                                    logger.info("Successfully moved to next book in series")
                                    return  # Continue with the new book
                                else:
                                    logger.error("Failed to move to next book in series")
                                    await self.cleanup_session("series progression failed")
                                    return
                            else:
                                logger.info("Stream has reached the end - cleaning up")
                                await self.cleanup_session("natural audio completion")
                                return
                        else:
                            logger.info(
                                f"ABS marked book finished with {time_remaining:.1f}s remaining - letting stream finish naturally")
                            # Don't cleanup yet, let it play out completely
                    else:
                        logger.info("ABS marked book as finished - cleaning up")
                        await self.cleanup_session("book completed by ABS")
                        return

            except TypeError as e:
                logger.warning(f"Session update error: {e} - session may be invalid or closed")
                # Continue with task to allow chapter update even if session update fails

            # Try to get current chapter
            try:
                current_chapter, chapter_array, bookFinished, isPodcast = await c.bookshelf_get_current_chapter(
                    self.bookItemID, updatedTime if 'updatedTime' in locals() else None)

                if not isPodcast and current_chapter and self.chapterArray and len(self.chapterArray) > 0:
                    # Check if current_chapter has a title key
                    chapter_title = current_chapter.get('title', 'Chapter 1')
                    logger.debug(f"Current Chapter Sync: {chapter_title}")
                    self.currentChapter = current_chapter
                    self.currentChapterTitle = chapter_title
                elif not isPodcast:
                    # Book has no chapters
                    self.currentChapter = None
                    self.currentChapterTitle = 'No Chapters'

            except Exception as e:
                logger.warning(f"Error getting current chapter: {e}")

            # Update announcement message if it exists  
            if self.announcement_message and self.context_voice_channel:
                announcement = self.announcement_message
                try:
                    voice_channel = self.context_voice_channel
                    guild_name = self.announcement_message.guild.name if self.announcement_message.guild else "Unknown Server"

                    updated_embed = self.create_announcement_embed(voice_channel, guild_name)

                    # Rate limit updating the card to 10 seconds
                    now = datetime.now()
                    msg_id = self.announcement_message.id
                    if not hasattr(self, '_last_patch_timestamps'):
                        self._last_patch_timestamps = {}
                    last_update = self._last_patch_timestamps.get(msg_id,
                                                                  now.replace(second=0, microsecond=0) - timedelta(
                                                                      seconds=10))

                    if (now - last_update).total_seconds() >= 10:
                        announcement = self.announcement_message
                        selection = (self.sessionID, self.bookItemID, getattr(self, 'episodeId', None), msg_id)
                        attachments = []
                        try:
                            attachments = await cover_attachments(
                                selection[1], updated_embed, announcement.attachments,
                                fetch_missing=self._announcement_cover_selection != selection)
                            if (self.announcement_message is not announcement or
                                    selection[:3] != (self.sessionID, self.bookItemID, getattr(self, 'episodeId', None))):
                                return
                            updated_announcement = await announcement.edit(
                                embed=updated_embed, attachments=attachments)
                            if (self.announcement_message is announcement and
                                    selection[:3] == (self.sessionID, self.bookItemID, getattr(self, 'episodeId', None))):
                                self.announcement_message = updated_announcement
                                self._announcement_cover_selection = selection
                                self._last_patch_timestamps[msg_id] = now
                                logger.debug("Updated announcement card")
                        finally:
                            for attachment in attachments:
                                if isinstance(attachment, discord.File):
                                    attachment.close()
                                    attachment.fp.close()

                except Exception as e:
                    logger.warning(f"Failed to update announcement card: {e}")
                    if isinstance(e, discord.NotFound) and self.announcement_message is announcement:
                        logger.info("Announcement message no longer exists, clearing reference")
                        self.announcement_message = None
                        self._announcement_cover_selection = None

        except Exception as e:
            logger.error(f"Unhandled error in session_update task: {e}")
            # Don't stop the task on errors, let it continue for the next interval

    def _session_snapshot(self):
        return (self.sessionID, self.audio_message, getattr(self, 'voice_state', None),
                getattr(self, 'audioObj', None))

    def _session_matches(self, session, state=None, *, pause_generation=None):
        current = self._session_snapshot()
        return (current[0] == session[0]
                and all(observed is captured for observed, captured in zip(current[1:], session[1:]))
                and (state is None or self.play_state == state)
                and (pause_generation is None or self._pause_generation == pause_generation))

    async def cleanup_session(self, reason="unknown", *, expected_session=None, expected_state=None,
                              expected_pause_generation=None):
        """Cleanup method that handles all session ending scenarios"""
        session = expected_session if expected_session is not None else self._session_snapshot()
        def still_current():
            return self._session_matches(session, expected_state,
                                         pause_generation=expected_pause_generation)
        if not still_current():
            return False
        voice_state = getattr(self, 'voice_state', None)
        audio_source = getattr(self, 'audioObj', None)
        guild_id = getattr(self, 'active_guild_id', None)
        logger.info(f"Cleaning up session - {reason}")

        # Update the announcement card if it exists 
        if self.announcement_message:
            try:
                now = datetime.now(tz=timeZone)
                formatted_time = now.strftime("%m-%d %H:%M:%S")

                # Calculate final progress if we have the data
                final_progress = "Unknown"
                if self.bookDuration and self.currentTime:
                    progress_percentage = min(100, (self.currentTime / self.bookDuration) * 100)
                    final_progress = f"{progress_percentage:.1f}%"

                formatted_duration = time_converter(self.bookDuration) if self.bookDuration else "Unknown"
                formatted_current = time_converter(self.currentTime) if self.currentTime else "Unknown"

                stopped_embed = Embed(
                    title="⏹️ Playback Stopped",
                    description=f"**{self.bookTitle or 'Unknown'}** playback has ended.",
                    color=0x95a5a6  # Gray color for stopped
                )

                # Add playback summary
                playback_summary = (
                    f"**Final Progress:** {final_progress}\n"
                    f"**Time Reached:** {formatted_current}\n"
                    f"**Total Duration:** {formatted_duration}\n"
                    f"**Ended At:** {formatted_time}"
                )
                stopped_embed.add_field(name="📊 Session Summary", value=playback_summary, inline=False)

                stopped_embed.set_footer(text=f"{s.bookshelf_traveller_footer} | Playback Ended")

                announcement = self.announcement_message
                attachments = await cover_attachments(
                    self.bookItemID, stopped_embed,
                    getattr(announcement, 'attachments', ()), fetch_missing=False)
                await announcement.edit(embed=stopped_embed, attachments=attachments)
                logger.debug("Updated announcement card to stopped state with summary")
            except Exception as e:
                logger.debug(f"Error updating announcement card: {e}")

        if not still_current():
            return False

        # Stop tasks
        if self.session_update.is_running():
            self.session_update.stop()
            logger.debug("Stopped session_update task")

        if self.auto_kill_session.is_running():
            self.auto_kill_session.stop()
            logger.debug("Stopped auto_kill_session task")

        # Stop voice playback if active
        # Invalidate any pending multi-track end callbacks before stopping voice
        self._playback_generation += 1
        self._advancing_track = False

        try:
            if voice_state:
                voice_state.stop()
                logger.debug("Stopped voice playback")
        except Exception as e:
            logger.debug(f"Error stopping voice playback: {e}")

        # Clean up audio object
        try:
            if audio_source:
                audio_source.cleanup()
                logger.debug("Cleaned up audio object")
        except Exception as e:
            logger.debug(f"Error cleaning audio object: {e}")

        # Disconnect from voice channel
        try:
            if voice_state:
                await voice_state.disconnect()
                # Retire the adapter's entry only for the client captured by
                # this session; never disconnect a replacement connection.
                if (guild_id is not None
                        and self.voice_adapter.voice_clients.get(guild_id) is voice_state):
                    self.voice_adapter.disconnect(guild_id)
                logger.debug("Disconnected from voice channel")
            elif guild_id:
                self.voice_adapter.disconnect(guild_id)
                logger.debug("Disconnected from voice channel via voice_adapter")
        except Exception as e:
            logger.debug(f"Error disconnecting from voice: {e}")

        if not still_current():
            return False

        # Close ABS session and all sessions
        if session[0]:
            try:
                await c.bookshelf_close_session(session[0])
                logger.debug(f"Closed ABS session: {session[0]}")
            except Exception as e:
                logger.debug(f"Error closing ABS session: {e}")

        if not still_current():
            return False

        # Clear bot presence
        try:
            if hasattr(self, 'client'):
                await self.client.change_presence(activity=None)
                logger.debug("Cleared bot presence")
        except Exception as e:
            logger.debug(f"Error clearing presence: {e}")

        if not still_current():
            return False

        # Reset all state variables
        try:
            self.sessionID = ''
            self.bookItemID = ''
            self.bookTitle = ''
            self.bookDuration = None
            self.currentTime = 0.0
            self.current_playback_time = 0
            self.activeSessions = max(0, self.activeSessions - 1)  # Prevent negative
            self.sessionOwner = None
            self.play_state = 'stopped'
            self.stream_started = False
            self.repeat_enabled = False

            # Clear message references
            self.audio_message = None
            self.announcement_message = None
            self.context_voice_channel = None
            self.current_channel = None
            self.active_guild_id = None

            # Reset chapter variables
            self.currentChapter = None
            self.chapterArray = None
            self.currentChapterTitle = ''
            self.newChapterTitle = ''
            self.found_next_chapter = False
            self.bookFinished = False
            self.nextTime = None

            # Reset series context
            self.seriesList = []
            self.seriesIndex = None
            self.previousBookID = None
            self.previousBookTime = None
            self.currentSeries = None
            self.isLastBookInSeries = False
            self.isFirstBookInSeries = False
            self.seriesBookCache = {}

            # Reset podcast context
            self.podcastEpisodes = []
            self.currentEpisodeIndex = None
            self.totalEpisodes = 0
            self.isFirstEpisode = False
            self.isLastEpisode = False
            self.currentEpisodeTitle = ''
            self.episodeInfo = None

            # Reset audio variables
            self.volume = 0.5
            self.audioObj = None
            self.audioTracks = []
            self.currentTrackIndex = 0
            self.voice_state = None

            logger.debug("Reset all state variables")
        except Exception as e:
            logger.error(f"Error resetting state variables: {e}")

        return True

    def _start_session_update(self):
        if self.session_update.is_running():
            self.session_update.restart()
        else:
            self.session_update.start()

    def _start_inactivity_timer(self):
        self._pause_generation += 1
        if self.auto_kill_session.is_running():
            self.auto_kill_session.restart(self._pause_generation)
        else:
            self.auto_kill_session.start(self._pause_generation)

    @tasks.loop(minutes=4)
    async def auto_kill_session(self, pause_generation=None):
        if pause_generation is None:
            pause_generation = self._pause_generation
        if pause_generation != self._pause_generation:
            return
        if self.play_state == 'paused' and self.audio_message is not None:
            logger.warning("Auto kill session task active! Playback was paused, verifying if session should be active.")
            paused_session = self._session_snapshot()
            paused_title = self.bookTitle
            channel = await self.bot.fetch_channel(self.current_channel)
            if not self._session_matches(paused_session, 'paused', pause_generation=pause_generation):
                return

            chan_msg = await channel.send(
                f"Current playback of **{paused_title}** will be stopped in **60 seconds** if no activity occurs.")
            try:
                if self._session_matches(paused_session, 'paused', pause_generation=pause_generation):
                    await asyncio.sleep(60)

                if self._session_matches(paused_session, 'paused', pause_generation=pause_generation):
                    await chan_msg.edit(
                        content=f'Current playback of **{paused_title}** has been stopped due to inactivity.')
                    if await self.cleanup_session('inactivity timeout', expected_session=paused_session,
                                                  expected_state='paused',
                                                  expected_pause_generation=pause_generation):
                        return
                logger.debug("Session resumed or replaced, deleting inactivity warning")
                await chan_msg.delete()
                if (self._session_matches(paused_session, pause_generation=pause_generation)
                        and self.play_state != 'paused'):
                    self.auto_kill_session.stop()
            except asyncio.CancelledError:
                try:
                    await chan_msg.delete()
                except discord.HTTPException as error:
                    logger.warning("Could not remove cancelled inactivity warning: %s", error)
                raise

    @auto_kill_session.before_loop
    async def _wait_inactivity_interval(self):
        loop = self.auto_kill_session
        await asyncio.sleep(loop.seconds + 60 * loop.minutes + 3600 * loop.hours)

    async def restart_media_from_beginning(self):
        """
        Restart the current media (book/podcast) from the beginning while preserving session properties.
        This method handles the complete restart process for both books and podcast episodes.
        """
        if not self.bookItemID:
            logger.error("Cannot restart - no active media session")
            return False

        try:
            # Store current session properties we want to preserve
            preserved_book_id = self.bookItemID
            preserved_title = self.bookTitle
            preserved_duration = self.bookDuration
            preserved_cover = self.cover_image
            preserved_chapter_array = self.chapterArray
            preserved_volume = self.volume
            preserved_session_owner = self.sessionOwner
            preserved_context = self.audio_context
            preserved_voice_channel = self.context_voice_channel
            preserved_current_channel = self.current_channel
            preserved_active_guild_id = self.active_guild_id
            preserved_username = self.username
            preserved_user_type = self.user_type
            preserved_current_playback_time = self.current_playback_time

            # Preserve series variables
            preserved_series = self.currentSeries
            preserved_series_list = self.seriesList.copy()
            preserved_series_index = self.seriesIndex
            preserved_series_enabled = self.seriesAutoplay
            preserved_is_first = self.isFirstBookInSeries
            preserved_is_last = self.isLastBookInSeries

            # Preserve podcast variables
            preserved_is_podcast = self.isPodcast
            preserved_podcast_episodes = self.podcastEpisodes.copy() if self.podcastEpisodes else []
            preserved_current_episode_index = self.currentEpisodeIndex
            preserved_total_episodes = self.totalEpisodes
            preserved_is_first_episode = self.isFirstEpisode
            preserved_is_last_episode = self.isLastEpisode
            preserved_current_episode_title = self.currentEpisodeTitle
            preserved_podcast_autoplay = self.podcastAutoplay
            preserved_episode_info = getattr(self, 'episodeInfo', None)

            # Close current session
            current_session_id = self.sessionID
            if current_session_id:
                logger.info(f"Closing current session {current_session_id} before restart")
                await c.bookshelf_close_session(current_session_id)

            # Use unified session builder to create new session from beginning
            if preserved_is_podcast and preserved_current_episode_index is not None:
                # For podcasts, restart the current episode
                audio, actual_start_time, session_id, book_title, book_duration = await self.build_session(
                    item_id=preserved_book_id,
                    force_restart=True,
                    episode_index=preserved_current_episode_index,
                    episodes=preserved_podcast_episodes
                )
            else:
                # For books, restart from beginning
                audio, actual_start_time, session_id, book_title, book_duration = await self.build_session(
                    item_id=preserved_book_id,
                    force_restart=True
                )

            logger.info(f"New session created: {session_id} (was: {current_session_id})")

            # Restore preserved properties
            self.bookTitle = preserved_title
            self.bookDuration = preserved_duration
            self.cover_image = preserved_cover
            self.chapterArray = preserved_chapter_array
            self.volume = preserved_volume
            self.sessionOwner = preserved_session_owner
            self.audio_context = preserved_context
            self.context_voice_channel = preserved_voice_channel
            self.current_channel = preserved_current_channel
            self.active_guild_id = preserved_active_guild_id
            self.username = preserved_username
            self.user_type = preserved_user_type
            self.isPodcast = preserved_is_podcast
            self.current_playback_time = preserved_current_playback_time

            # Restore series variables
            self.currentSeries = preserved_series
            self.seriesList = preserved_series_list
            self.seriesIndex = preserved_series_index
            self.seriesAutoplay = preserved_series_enabled
            self.isFirstBookInSeries = preserved_is_first
            self.isLastBookInSeries = preserved_is_last

            # Restore podcast variables
            self.podcastEpisodes = preserved_podcast_episodes
            self.currentEpisodeIndex = preserved_current_episode_index
            self.totalEpisodes = preserved_total_episodes
            self.isFirstEpisode = preserved_is_first_episode
            self.isLastEpisode = preserved_is_last_episode
            self.currentEpisodeTitle = preserved_current_episode_title
            self.podcastAutoplay = preserved_podcast_autoplay
            if preserved_episode_info:
                self.episodeInfo = preserved_episode_info

            self.currentTime = 0.0

            # Set to first chapter if it's a book with chapters
            if not self.isPodcast and self.chapterArray and len(self.chapterArray) > 0:
                self.chapterArray.sort(key=lambda x: float(x.get('start', 0)))
                first_chapter = self.chapterArray[0]
                self.currentChapter = first_chapter
                self.currentChapterTitle = first_chapter.get('title', 'Chapter 1')
            elif self.isPodcast:
                # For podcasts, set the episode title
                if self.currentEpisodeIndex is not None and self.podcastEpisodes:
                    current_episode = self.podcastEpisodes[self.currentEpisodeIndex]
                    episode_number = current_episode.get('episode')
                    if episode_number is not None:
                        self.currentChapterTitle = f"Episode {episode_number}"
                    else:
                        if self.currentEpisodeIndex == 0:
                            self.currentChapterTitle = "Latest Episode"
                        else:
                            self.currentChapterTitle = f"Episode {self.currentEpisodeIndex + 1}"

            # Reset playback state
            self.play_state = 'playing'
            self.audioObj = audio

            # Apply preserved volume to new audio object
            audio.volume = preserved_volume


            logger.info(f"Successfully restarted media from beginning. New session: {self.sessionID}")
            return True

        except Exception as e:
            logger.error(f"Error restarting media from beginning: {e}")
            return False

    # Random Functions ------------------------

    # Change Chapter Function
    async def move_chapter(self, target_index=None, relative_move=None):
        """
        Navigate to a chapter by absolute index or relative movement.
    
        Args:
            target_index: Absolute chapter index (0-based) to navigate to
            relative_move: Relative movement (+1 for next, -1 for previous)
    
        Note: Provide either target_index OR relative_move, not both
        """
        logger.info(f"Executing move_chapter with target_index={target_index}, relative_move={relative_move}")

        # Check if chapter data exists
        if not self.currentChapter or not self.chapterArray:
            logger.warning("No chapter data available for this book. Cannot navigate chapters.")
            self.found_next_chapter = False
            return

        # Check if bookFinished flag is set
        if self.bookFinished:
            logger.info("Book is already finished, cannot navigate chapters.")
            self.found_next_chapter = False
            return

        try:
            # Get current chapter index
            current_chapter_id = int(self.currentChapter.get('id', 0))
            current_index = next((i for i, ch in enumerate(self.chapterArray)
                                  if int(ch.get('id', 0)) == current_chapter_id), 0)

            # Calculate target index
            if target_index is not None:
                next_index = target_index
            elif relative_move is not None:
                next_index = current_index + relative_move
            else:
                logger.error("Must provide either target_index or relative_move")
                self.found_next_chapter = False
                return

            # Handle boundary conditions
            max_index = len(self.chapterArray) - 1

            # Handle going past the end
            if next_index > max_index:
                if self.repeat_enabled:
                    logger.info("Reached final chapter with repeat enabled - restarting book")

                    # Stop the session update task before restart
                    if self.session_update.is_running():
                        self.session_update.stop()

                    # Handle restart directly
                    restart_success = await self.restart_media_from_beginning()
                    if restart_success:
                        # Send manual session sync
                        try:
                            updatedTime, duration, serverCurrentTime, finished_book = await c.bookshelf_session_update(
                                item_id=self.bookItemID,
                                session_id=self.sessionID,
                                current_time=updateFrequency - 0.5,
                                next_time=0.0)

                            self.currentTime = updatedTime
                            self.nextTime = None
                        except Exception as e:
                            logger.error(f"Error syncing restart position: {e}")

                        # Set the chapter info for the UI callback to use
                        if self.chapterArray and len(self.chapterArray) > 0:
                            first_chapter = self.chapterArray[0]
                            self.newChapterTitle = first_chapter.get('title', 'Chapter 1')
                        else:
                            self.newChapterTitle = 'Chapter 1'

                        # Restart the session update task
                        self._start_session_update()
                        self.found_next_chapter = True
                        return
                    else:
                        logger.error("Restart failed during chapter navigation")
                        await self.cleanup_session("restart failed")
                        self.found_next_chapter = False
                        return

                elif self.seriesAutoplay and self.currentSeries and not self.isLastBookInSeries:
                    logger.info(
                        "Reached final chapter - moving to next book in series")  # Stop the session update task before moving to next book                                             if self.session_update.is_running():

                    # Stop the session update task before moving to next book
                    if self.session_update.is_running():
                        self.session_update.stop()

                    # Mark the book as complete
                    try:
                        await c.bookshelf_mark_book_finished(self.bookItemID, self.sessionID)
                        logger.info(f"Successfully marked book {self.bookItemID} as finished before series progression")
                    except Exception as e:
                        logger.warning(f"Failed to mark book as finished before series progression: {e}")

                    success = await self.move_to_series_book(
                        "next")  # Move to next book in series                                                                         success = await self.move_to_next_book_in_series()
                    if success:
                        # Set the chapter info for the UI callback to use
                        self.newChapterTitle = self.currentChapterTitle
                        self.found_next_chapter = True

                        if self.seriesIndex is not None:
                            self.isFirstBookInSeries = self.seriesIndex == 0
                            self.isLastBookInSeries = self.seriesIndex == len(self.seriesList) - 1
                            logger.info(
                                f"Updated series position: book {self.seriesIndex + 1}/{len(self.seriesList)}, first={self.isFirstBookInSeries}, last={self.isLastBookInSeries}")

                        return
                    else:
                        logger.error("Failed to move to next book in series")
                        await self.cleanup_session("series progression failed")
                        self.found_next_chapter = False
                        return
                else:
                    # Normal completion handling
                    logger.info("Skipped past final chapter - marking complete and cleaning up")
                    await c.bookshelf_mark_book_finished(self.bookItemID, self.sessionID)
                    await self.cleanup_session("completed via chapter skip")
                    self.found_next_chapter = False
                    return

            # Handle going before the beginning
            if next_index < 0:
                logger.info("Attempting to go before first chapter, staying at first chapter")
                next_index = 0

            # Get target chapter
            target_chapter = self.chapterArray[next_index]

            # Stop current session update task
            self.session_update.stop()

            # Close current session
            await c.bookshelf_close_session(self.sessionID)

            # Get chapter start time
            chapter_start = float(target_chapter.get('start'))
            self.newChapterTitle = target_chapter.get('title', 'Unknown Chapter')

            logger.info(f"Selected Chapter: {self.newChapterTitle}, Starting at: {chapter_start}")

            # Use unified session builder
            audio, currentTime, sessionID, bookTitle, bookDuration = await self.build_session(
                item_id=self.bookItemID,
                start_time=chapter_start
            )

            self.currentChapter = target_chapter
            self.currentChapterTitle = target_chapter.get('title', 'Unknown Chapter')
            logger.info(f"Updated current chapter to: {self.currentChapterTitle}")

            # Send manual session sync with new session ID
            logger.info(f"Updating new session {sessionID} to position {chapter_start}")
            try:
                updatedTime, duration, serverCurrentTime, finished_book = await c.bookshelf_session_update(
                    item_id=self.bookItemID,
                    session_id=self.sessionID,
                    current_time=updateFrequency - 0.5,
                    next_time=self.nextTime)

                self.currentTime = updatedTime
                logger.info(f"Session update successful: {updatedTime}")
            except Exception as e:
                logger.error(f"Error updating session: {e}")

            # Clear nextTime
            self.nextTime = None

            # Verify chapter information with server
            try:
                verified_chapter, _, _, _ = await c.bookshelf_get_current_chapter(
                    item_id=self.bookItemID, current_time=chapter_start)

                if verified_chapter:
                    verified_title = verified_chapter.get('title')
                    logger.info(f"Server verified chapter title: {verified_title}")

                    # If there's a mismatch, update to the server's version
                    if verified_title != self.currentChapterTitle:
                        logger.warning(
                            f"Chapter title mismatch! Local: {self.currentChapterTitle}, Server: {verified_title}")
                        self.currentChapter = verified_chapter
                        self.currentChapterTitle = verified_title
            except Exception as e:
                logger.error(f"Error verifying chapter info: {e}")

            self._start_session_update()
            self.found_next_chapter = True

        except (TypeError, ValueError) as e:
            logger.error(f"Error in move_chapter: {e}")
            self.found_next_chapter = False

    def modified_message(self, color, chapter):
        now = datetime.now(tz=timeZone)
        formatted_time = now.strftime("%m-%d %H:%M:%S")

        # Calculate progress percentage and time progressed
        progress_percentage = 0
        if self.bookDuration and self.bookDuration > 0 and self.currentTime is not None:
            safe_current_time = min(self.currentTime, self.bookDuration)
            progress_percentage = (safe_current_time / self.bookDuration) * 100
            progress_percentage = round(progress_percentage, 1)
            progress_percentage = max(0, min(100, progress_percentage))

        formatted_duration = time_converter(self.bookDuration) if self.bookDuration else "Unknown"
        formatted_current = time_converter(self.currentTime) if self.currentTime is not None else "Unknown"

        # Prepare series/episode info if available
        series_info = None
        if self.isPodcast and hasattr(self, 'currentEpisodeIndex') and self.currentEpisodeIndex is not None:
            # Get actual episode number if available
            current_episode = self.podcastEpisodes[self.currentEpisodeIndex]
            episode_number = current_episode.get('episode')

            # Position in chronological order (1 = newest, 2 = second newest, etc.)
            position_in_list = self.currentEpisodeIndex + 1

            if episode_number is not None:
                try:
                    # Use actual episode number with chronological position
                    episode_display = f"Episode {episode_number} ({position_in_list} of {self.totalEpisodes})"
                except (ValueError, TypeError):
                    # Fallback to position-based
                    episode_display = f"Episode {position_in_list} ({position_in_list} of {self.totalEpisodes})"
            else:
                # No episode number available, use position-based with context
                if self.currentEpisodeIndex == 0:
                    episode_display = f"Latest Episode (1 of {self.totalEpisodes})"
                else:
                    episode_display = f"Episode {position_in_list} ({position_in_list} of {self.totalEpisodes})"

            series_info = {
                'name': episode_display,
                'current': self.currentEpisodeIndex + 1,
                'total': self.totalEpisodes
            }
        elif self.currentSeries and self.seriesIndex is not None:
            series_info = {
                'name': self.currentSeries['name'],
                'current': self.seriesIndex + 1,
                'total': len(self.seriesList)
            }

        return create_playback_embed(
            book_title=self.bookTitle or "Unknown Book",
            chapter_title=chapter or "Unknown Chapter",
            progress=f"{progress_percentage}%",
            current_time=formatted_current,
            duration=formatted_duration,
            username=self.username or "Unknown User",
            user_type=self.user_type or "user",
            cover_image=self.cover_image or "",
            color=color,
            volume=self.volume or 0.0,
            timestamp=formatted_time,
            version=s.versionNumber,
            repeat_enabled=self.repeat_enabled,
            series_info=series_info,
            is_podcast=self.isPodcast
        )

    # Audio Core Functions
    @check_session_control("start")
    async def _play_audio_core(self, ctx, book, startover=False, episode=1):
        if not self.bot.is_ready() or not ctx.user.voice:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot is not ready or author not in voice channel, please try again later.",
                           ephemeral=True)
            return

        logger.info(f"executing command /play")

        # Defer the response right away to prevent "interaction already responded to" errors
        if not ctx.response.is_done():
            await ctx.response.defer(ephemeral=True)

        # Handle 'random' book selection here
        random_selected = False
        random_book_title = None
        if book.lower() == 'random':
            logger.info('Random book option selected, selecting a surprise book!')
            try:
                titles_ = await c.bookshelf_get_valid_books()
                titles_count = len(titles_)
                logger.info(f"Total Title Count: {titles_count}")

                if titles_count == 0:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="No books found in your library to play randomly.", ephemeral=True)
                    return

                random_title_index = random.randint(0, titles_count - 1)
                random_book = titles_[random_title_index]
                random_book_title = random_book.get('title')
                book = random_book.get('id')
                random_selected = True

                logger.info(f'Surprise! {random_book_title} has been selected to play')
            except Exception as e:
                logger.error(f"Error selecting random book: {e}")
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Error selecting a random book. Please try again.", ephemeral=True)
                return

        try:
            # First, determine if this is a podcast or book
            item_details = await c.bookshelf_get_item_details(book)
            media_type = item_details.get('mediaType', 'book')

            # Proceed with the normal playback flow using the book ID
            current_chapter, chapter_array, bookFinished, isPodcast = await c.bookshelf_get_current_chapter(
                item_id=book)

            if current_chapter is None and not isPodcast:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Error retrieving chapter information. The item may be invalid or inaccessible.",
                               ephemeral=True)
                return

            if bookFinished and not startover:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(
                    content="This book is marked as finished. Use the `startover: True` option to play it from the beginning.",
                    ephemeral=True)
                return

            if self.activeSessions >= 1:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(
                    content=f"Bot can only play one session at a time, please stop your other active session and try again! Current session owner: {self.sessionOwner}",
                    ephemeral=True)
                return

            # Handle episode selection for podcasts
            episodes = await c.bookshelf_get_podcast_episodes(book) if isPodcast else None
            episode_index = 0  # Default to newest episode
            if isPodcast and episode > 1:
                episode_index = episode - 1  # Convert 1-based to 0-based

            # Use unified session builder
            audio, currentTime, sessionID, bookTitle, bookDuration = await self.build_session(
                item_id=book,
                # if True, start time will be zero
                force_restart=startover,
                episode_index=episode_index,
                episodes=episodes
            )

            self.currentTime = currentTime
            self.isPodcast = isPodcast

            # Setup context based on media type
            if isPodcast:
                self.setup_podcast_context(episodes, episode_index)
                # Clear chapter variables for podcasts
                self.currentChapter = None
                self.chapterArray = None
                self.currentChapterTitle = 'No Chapters'
            else:
                await self.setup_series_context(book)

                if startover:
                    if chapter_array and len(chapter_array) > 0:
                        # Book has chapters - use first chapter
                        chapter_array.sort(key=lambda x: float(x.get('start', 0)))
                        first_chapter = chapter_array[0]
                        self.currentChapter = first_chapter
                        self.currentChapterTitle = first_chapter.get('title', 'Chapter 1')
                    else:
                        # Book has no chapters - clear chapter info
                        self.currentChapter = None
                        self.currentChapterTitle = 'No Chapters'
                else:
                    # Not starting over - use current chapter data or detect no chapters
                    if current_chapter and chapter_array and len(chapter_array) > 0:
                        self.currentChapter = current_chapter
                        self.currentChapterTitle = current_chapter.get('title', 'Chapter 1')
                    else:
                        # No chapter data available
                        self.currentChapter = None
                        self.currentChapterTitle = 'No Chapters'

            # Retrieve current user information
            username, user_type, user_locked = await c.bookshelf_auth_test()

            # ABS User Vars
            self.username = username
            self.user_type = user_type
            self.cover_image = ''

            # Session Vars
            self.sessionOwner = ctx.user.name
            self.current_playback_time = 0
            self.audio_context = ctx
            self.active_guild_id = ctx.guild_id

            # Chapter Vars
            self.chapterArray = chapter_array
            self.bookFinished = False  # Force locally to False. If it were True, it would've exited sooner. Startover needs this to be False.
            self.current_channel = ctx.channel_id
            self.play_state = 'playing'

            if self.currentTime is None:
                logger.warning(f"currentTime is None after build_session, using 0.0 as fallback")
                self.currentTime = 0.0

            # Create embedded message
            display_chapter = self.currentChapterTitle
            if isPodcast:
                current_episode = self.podcastEpisodes[self.currentEpisodeIndex]
                episode_number = current_episode.get('episode')
                position_in_list = self.currentEpisodeIndex + 1

                if episode_number is not None:
                    display_chapter = f"Episode {episode_number}"
                else:
                    if self.currentEpisodeIndex == 0:
                        display_chapter = "Latest Episode"
                    else:
                        display_chapter = f"Episode {position_in_list}"
            else:
                display_chapter = self.currentChapterTitle

            embed_message = self.modified_message(color=ctx.user.accent_color, chapter=display_chapter)

            # check if bot currently connected to voice
            if not getattr(self, "voice_state", None):
                # if we haven't already joined a voice channel
                try:
                    # Connect to voice channel and start task
                    guild_id = ctx.guild.id
                    channel = ctx.user.voice.channel

                    await self._connect_voice(guild_id, channel)

                    self._start_session_update()

                    # Customize message based on media type and options
                    if isPodcast:
                        episode_num = episode_index + 1
                        total_eps = self.totalEpisodes
                        start_message = f"🎙️ Starting podcast episode {episode_num}/{total_eps}: **{bookTitle}**"
                    else:
                        start_message = "Beginning audio stream"
                        if random_selected:
                            start_message = f"🎲 Randomly selected: **{random_book_title}**\n{start_message}"
                        if startover:
                            start_message += " from the beginning!"
                        else:
                            start_message += "!"

                    # Stop auto kill session task
                    if self.auto_kill_session.is_running():
                        self.auto_kill_session.stop()

                    files = []
                    try:
                        files = await cover_attachments(book, embed_message)
                    except Exception:
                        embed_message.set_image(url=None)
                        logger.warning("Could not load playback artwork", exc_info=True)
                    try:
                        self.audio_message = await ctx.followup.send(
                            wait=True,
                            content=start_message,
                            embed=embed_message,
                            files=files,
                            view=self.get_current_playback_buttons()
                        )
                    finally:
                        for file in files:
                            file.close()
                            file.fp.close()

                    logger.info(
                        f"Created audio message with ID: {self.audio_message.id} in channel: {self.audio_message.channel.id}")
                    # Store reference to voice channel for updates
                    self.context_voice_channel = ctx.user.voice.channel

                    logger.info(f"Beginning audio stream" + (" from the beginning" if startover else ""))

                    self.activeSessions += 1

                    # Set appropriate presence
                    if isPodcast:
                        await self.client.change_presence(activity=Activity(name=f"🎙️ {self.bookTitle}",
                                                                                   type=ActivityType.listening))
                    else:
                        await self.client.change_presence(activity=Activity(name=f"{self.bookTitle}",
                                                                                   type=ActivityType.listening))

                    # Start audio playback
                    self.voice_adapter.play(self.active_guild_id, audio)

                except Exception as e:
                    # Stop Any Associated Tasks
                    if self.session_update.is_running():
                        self.session_update.stop()
                    # Close ABS session
                    await c.bookshelf_close_session(sessionID)
                    # Cleanup discord interactions
                    if getattr(self, "voice_state", None):
                        self.voice_adapter.disconnect(guild_id)
                    if audio:
                        audio.cleanup()
                    self.audio_message = None
                    self.announcement_message = None
                    self.context_voice_channel = None

                    logger.error(f"Error starting playback: {e}")
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Error starting playback: {str(e)}")

            else:
                # voice_state already exists -> must still start playback
                guild_id = ctx.guild.id
                channel = ctx.user.voice.channel

                await self._connect_voice(guild_id, channel)

                if not self.session_update.is_running():
                    self._start_session_update()

                self.activeSessions += 1

                await self.client.change_presence(activity=Activity(
                    name=f"🎙️ {self.bookTitle}",
                    type=ActivityType.listening
                ))

                self.voice_adapter.play(self.active_guild_id, audio)

        except Exception as e:
            logger.error(f"Unhandled error in play_audio: {e}")
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"An error occurred while trying to play this content: {str(e)}", ephemeral=True)

    # Commands --------------------------------

    # Main play command, place class variables here since this is required to play audio
    @app_commands.command(name="play", description="Play audio from AudiobookShelf")
    @app_commands.guild_only()
    @app_commands.describe(book="Enter a book title or 'random' for a surprise")
    @app_commands.describe(startover="Start the book from the beginning instead of resuming")
    @app_commands.describe(episode="For podcasts: episode number to play (1 = newest, 2 = second newest, etc.)")
    async def play_audio(self, ctx: discord.Interaction, book: str, startover: bool = False, episode: app_commands.Range[int, 1] = 1):
        await self._play_audio_core(ctx, book, startover, episode)

    # Pause audio, stops tasks, keeps session active.
    @app_commands.command(name="pause", description="pause audio")
    @app_commands.guild_only()
    @check_session_control()
    async def pause_audio(self, ctx: discord.Interaction):
        if getattr(self, "voice_state", None):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Pausing Audio", ephemeral=True)
            logger.info(f"executing command /pause")
            self.voice_state.pause()
            logger.info("Pausing Audio")
            self.play_state = 'paused'
            # Stop Any Tasks Running and start autokill task
            if self.session_update.is_running():
                self.session_update.stop()
            self._start_inactivity_timer()
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)

    # Resume Audio, restarts tasks, session is kept open
    @app_commands.command(name="resume", description="resume audio")
    @app_commands.guild_only()
    @check_session_control()
    async def resume_audio(self, ctx: discord.Interaction):
        if getattr(self, "voice_state", None):
            if self.sessionID != "":
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Resuming Audio", ephemeral=True)
                logger.info(f"executing command /resume")
                # Resume Audio Stream
                self.voice_state.resume()
                logger.info("Resuming Audio")
                # Stop auto kill session task and start session
                if self.auto_kill_session.is_running():
                    logger.info("Stopping auto kill session backend task.")
                    self.auto_kill_session.stop()
                self.play_state = 'playing'
                self._start_session_update()
            else:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)

    @app_commands.command(name="change-chapter", description="Navigate to a specific chapter or use next/previous.")
    @app_commands.guild_only()
    @app_commands.describe(option="Select 'next', 'previous', or enter a chapter number")
    @check_session_control()
    async def change_chapter(self, ctx: discord.Interaction, option: str):
        if not getattr(self, "voice_state", None):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)
            return

        if self.isPodcast:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Item type is not book, chapter skip disabled", ephemeral=True)
            return

        # Check if we have chapter data
        if not self.currentChapter or not self.chapterArray:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="This book doesn't have chapter information. Chapter navigation is not available.",
                           ephemeral=True)
            return

        # Handle different option types
        if option == "next":
            await self.move_chapter(relative_move=1)
            operation_desc = "next chapter"
        elif option == "previous":
            await self.move_chapter(relative_move=-1)
            operation_desc = "previous chapter"
        elif option.isdigit():
            target_chapter_num = int(option)

            # Validate chapter number (1-based input, convert to 0-based index)
            if not self.chapterArray or target_chapter_num < 1 or target_chapter_num > len(self.chapterArray):
                chapter_count = len(self.chapterArray) if self.chapterArray else 0
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Invalid chapter number. This book has {chapter_count} chapters. "
                                       f"Please enter a number between 1 and {chapter_count}.",
                               ephemeral=True)
                return

            target_index = target_chapter_num - 1  # Convert to 0-based
            await self.move_chapter(target_index=target_index)
            operation_desc = f"Chapter {target_chapter_num}"
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Invalid option. Use 'next', 'previous', or enter a chapter number.", ephemeral=True)
            return

        # Stop auto kill session task
        if self.auto_kill_session.is_running():
            logger.info("Stopping auto kill session backend task.")
            self.auto_kill_session.stop()

        # Check if session was cleaned up (book completed)
        session_was_cleaned_up = not self.sessionID

        if self.found_next_chapter:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Moving to {operation_desc}: {self.newChapterTitle}", ephemeral=True)
            self.voice_adapter.play(self.active_guild_id, self.audioObj)
        elif session_was_cleaned_up:
            # Book completed or restarted - this is success, not failure
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="📚 Book completed!", ephemeral=True)
        else:
            # Actual navigation failure
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Cannot navigate to {operation_desc}.", ephemeral=True)

        # Reset variable
        self.found_next_chapter = False

    @app_commands.command(name="volume", description="change the volume for the bot")
    @app_commands.guild_only()
    @app_commands.describe(volume="Must be between 1 and 100")
    @check_session_control()
    async def volume_adjuster(self, ctx: discord.Interaction, volume: int = -1):
        if getattr(self, "voice_state", None):
            audio = self.audioObj

            if volume == -1:
                status = "muted" if self.volume == 0 else f"{self.volume * 100}%"
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Volume currently set to: {status}", ephemeral=True)
            elif 0 <= volume <= 100:
                volume_float = float(volume / 100)
                audio.volume = volume_float
                self.volume = audio.volume
                status = "muted" if volume == 0 else f"{volume}%"
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Volume set to: {status}", ephemeral=True)
            else:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Invalid Entry", ephemeral=True)
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)

    @app_commands.command(name="stop", description="Will disconnect from the voice channel and stop audio.")
    @app_commands.guild_only()
    @check_session_control()
    async def stop_audio(self, ctx: discord.Interaction):
        guild_has_voice = ctx.guild and ctx.guild.id in self.voice_adapter.voice_clients
        if getattr(self, "voice_state", None) or guild_has_voice:
            logger.info(f"executing command /stop")
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Stopping playback.", ephemeral=True)
            await self.cleanup_session("manual stop command")
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Not connected to voice.", ephemeral=True)

    @app_commands.command(name="close-all-sessions",
                   description="DEBUGGING PURPOSES, close all active ABS sessions. Takes up to 60 seconds.")
    @app_commands.guild_only()
    @app_commands.describe(max_items="max number of items to attempt to close, default=100")
    @app_commands.check(is_bot_owner)
    async def close_active_sessions(self, ctx: discord.Interaction, max_items: int = 50):
        # Wait for task to complete
        if not ctx.response.is_done():
            await ctx.response.defer()

        # Add warning if there's active playback
        if self.activeSessions > 0 and self.sessionID:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(
                "⚠️ **WARNING**: You have active audio playback running. "
                "This command will close the ABS session, which means:\n"
                "• Audio will continue playing but won't sync progress\n"
                "• You should use `/stop` to properly end playback first\n\n"
                "Proceeding with session cleanup...",
                ephemeral=True
            )

        openSessionCount, closedSessionCount, failedSessionCount = await c.bookshelf_close_all_sessions(max_items)

        await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content=f"Result of attempting to close sessions. success: {closedSessionCount}, "
                               f"failed: {failedSessionCount}, total: {openSessionCount}", ephemeral=True)

    @app_commands.command(name='refresh', description='re-sends your current playback card.')
    @check_session_control()
    async def refresh_play_card(self, ctx: discord.Interaction):
        if getattr(self, "voice_state", None):
            selected_session = self._session_snapshot()
            selected_item = self.bookItemID
            selected_chapter = self.currentChapterTitle
            if not ctx.response.is_done():
                await ctx.response.defer(ephemeral=True)
            try:
                current_chapter, chapter_array, bookFinished, isPodcast = await c.bookshelf_get_current_chapter(
                    selected_item)
                selected_chapter = current_chapter.get('title')
            except Exception as e:
                logger.error(f"Error trying to fetch chapter title. {e}")

            if not self._session_matches(selected_session) or self.bookItemID != selected_item:
                await ctx.followup.send("Playback changed before the card was ready. Please try again.", ephemeral=True)
                return
            self.currentChapterTitle = selected_chapter
            embed_message = self.modified_message(color=ctx.user.accent_color, chapter=selected_chapter)
            files = []
            try:
                files = await cover_attachments(selected_item, embed_message)
            except Exception:
                embed_message.set_image(url=None)
                logger.warning("Could not load playback card artwork", exc_info=True)
            try:
                if not self._session_matches(selected_session) or self.bookItemID != selected_item:
                    await ctx.followup.send("Playback changed before the card was ready. Please try again.", ephemeral=True)
                    return
                await ctx.followup.send(embed=embed_message, files=files,
                                        view=self.get_current_playback_buttons(), ephemeral=True)
            finally:
                for file in files:
                    file.close()
                    file.fp.close()
        else:
            return await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Bot not in voice channel or an error has occured. Please try again later!",
                                  ephemeral=True)

    @app_commands.command(name="toggle-series-autoplay", description="Toggle automatic series progression on/off")
    @check_session_control()
    async def toggle_series_autoplay(self, ctx: discord.Interaction):
        if not self.voice_state or self.play_state == 'stopped':
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No active playback session found.", ephemeral=True)
            return

        if self.isPodcast:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("This command is for book series. Use `/toggle-podcast-autoplay` for podcasts.",
                           ephemeral=True)
            return

        if not self.currentSeries:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Current book is not part of a series.", ephemeral=True)
            return

        self.seriesAutoplay = not self.seriesAutoplay
        status = "enabled" if self.seriesAutoplay else "disabled"

        series_info = ""
        if self.currentSeries and self.seriesAutoplay:
            current_pos = self.seriesIndex + 1 if self.seriesIndex is not None else "?"
            total_books = len(self.seriesList)
            series_info = f"\nCurrently playing book {current_pos}/{total_books} in '{self.currentSeries['name']}'"

        await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"Series auto-progression {status}.{series_info}", ephemeral=True)

    @app_commands.command(name="toggle-podcast-autoplay", description="Toggle automatic podcast episode progression on/off")
    @check_session_control()
    async def toggle_podcast_autoplay(self, ctx: discord.Interaction):
        if not self.voice_state or self.play_state == 'stopped':
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No active playback session found.", ephemeral=True)
            return

        if not self.isPodcast:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("This command is for podcasts. Use `/toggle-series-autoplay` for book series.",
                           ephemeral=True)
            return

        self.podcastAutoplay = not self.podcastAutoplay
        status = "enabled" if self.podcastAutoplay else "disabled"

        episode_info = ""
        if self.podcastAutoplay and self.podcastEpisodes:
            current_pos = self.currentEpisodeIndex + 1 if self.currentEpisodeIndex is not None else "?"
            total_episodes = len(self.podcastEpisodes)
            episode_info = f"\nCurrently playing episode {current_pos}/{total_episodes}"

        await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"Podcast auto-progression {status}.{episode_info}", ephemeral=True)

    @app_commands.command(name="series-info", description="Show information about the current series")
    async def series_info_command(self, ctx: discord.Interaction):
        if not self.voice_state or self.play_state == 'stopped':
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No active playback session found.", ephemeral=True)
            return

        if not self.currentSeries:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Current book is not part of a series.", ephemeral=True)
            return

        selected_session = self._session_snapshot()
        selected_item = self.bookItemID
        selected_title = self.bookTitle
        if not ctx.response.is_done():
            await ctx.response.defer(ephemeral=True)

        series_name = self.currentSeries['name']
        current_book = self.seriesIndex + 1 if self.seriesIndex is not None else "?"
        total_books = len(self.seriesList)
        auto_progression = "enabled" if self.seriesAutoplay else "disabled"

        # Get titles of previous and next books if available
        prev_book_info = ""
        next_book_info = ""

        if self.seriesIndex is not None:
            if self.seriesIndex > 0:
                prev_book_id = self.seriesList[self.seriesIndex - 1]
                try:
                    prev_details = await c.bookshelf_get_item_details(prev_book_id)
                    prev_title = prev_details.get('title', 'Unknown')
                    prev_book_info = f"**Previous:** {prev_title}\n"
                except:
                    prev_book_info = "**Previous:** Available\n"

            if self.seriesIndex < len(self.seriesList) - 1:
                next_book_id = self.seriesList[self.seriesIndex + 1]
                try:
                    next_details = await c.bookshelf_get_item_details(next_book_id)
                    next_title = next_details.get('title', 'Unknown')
                    next_book_info = f"**Next:** {next_title}\n"
                except:
                    next_book_info = "**Next:** Available\n"

        embed = Embed(
            title=f"📚 Series: {series_name}",
            description=f"Currently playing book {current_book} of {total_books}",
            color=ctx.user.accent_color
        )

        series_details = (
            f"**Current Book:** {selected_title}\n"
            f"{prev_book_info}"
            f"{next_book_info}"
            f"**Auto-progression:** {auto_progression}"
        )

        embed.add_field(name="Series Information", value=series_details, inline=False)

        embed.set_footer(text=f"{s.bookshelf_traveller_footer} | Series Info")

        files = []
        try:
            files = await cover_attachments(selected_item, embed)
        except Exception:
            embed.set_image(url=None)
            logger.warning("Could not load series information artwork", exc_info=True)
        try:
            if not self._session_matches(selected_session) or self.bookItemID != selected_item:
                await ctx.followup.send("Playback changed before the series information was ready.", ephemeral=True)
                return
            await ctx.followup.send(embed=embed, files=files, ephemeral=True)
        finally:
            for file in files:
                file.close()
                file.fp.close()

    @app_commands.command(name="announce", description="Create a public announcement card for the current playback session")
    @check_session_control("announce")
    async def announce_playback(self, ctx: discord.Interaction):
        """
        Creates a public (non-ephemeral) playbook card to invite others to join the listening session.
        Available to bot owner and the user who started the current playback session.
        """
        if not self.voice_state or self.play_state == 'stopped':
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No active playback session found. Start playing audio first.", ephemeral=True)
            return

        # Get current voice channel
        voice_channel = self.voice_state.channel
        if not voice_channel:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Unable to determine current voice channel.", ephemeral=True)
            return

        selected_session = self._session_snapshot()
        selected_item = self.bookItemID
        selected_title = self.bookTitle
        if not ctx.response.is_done():
            await ctx.response.defer(ephemeral=False)

        # Create the announcement embed
        embed_message = self.create_announcement_embed(voice_channel, ctx.guild.name)

        try:
            # Get detailed information
            item_details = await c.bookshelf_get_item_details(selected_item)
            logger.info(f"Item details for announcement: {item_details}")

            # Build announcement message
            announcement_parts = ["📢 **Now Playing:**", f"**{selected_title}**"]

            if self.isPodcast:
                # For podcasts, get podcast title and author
                podcast_author = item_details.get('author', 'Unknown Podcast Host')
                logger.info(f"Podcast author from item_details: '{podcast_author}'")

                # Get the actual podcast title (not episode title)
                podcast_endpoint = f"/items/{selected_item}"
                podcast_response = await c.bookshelf_conn(GET=True, endpoint=podcast_endpoint)
                if podcast_response.status_code == 200:
                    podcast_data = podcast_response.json()
                    podcast_title = podcast_data['media']['metadata'].get('title', 'Unknown Podcast')
                    announcement_parts.append(f"*from {podcast_title}*")

                if podcast_author and podcast_author != 'Unknown Podcast Host':
                    announcement_parts.append(f"hosted by {podcast_author}")
            else:
                # Get detailed book information
                author = item_details.get('author', 'Unknown Author')
                series = item_details.get('series', '')
                narrator = item_details.get('narrator', '')

                if series:
                    announcement_parts.append(f"*{series}*")

                announcement_parts.append(f"by {author}")

                if narrator and narrator != 'Unknown Narrator':
                    announcement_parts.append(f"Read by {narrator}")

            announcement_parts.append(f"\nJoin us in {voice_channel.mention}!")
            announcement_content = "\n".join(announcement_parts)

        except Exception as e:
            logger.error(f"Error getting book details for announcement: {e}")
            # Fallback to basic announcement
            announcement_content = f"📢 **Now Playing**\n**{selected_title}**\nJoin us in {voice_channel.mention}!"

        files = []
        try:
            files = await cover_attachments(selected_item, embed_message)
        except Exception:
            embed_message.set_image(url=None)
            logger.warning("Could not load announcement artwork", exc_info=True)
        try:
            if not self._session_matches(selected_session) or self.bookItemID != selected_item:
                await ctx.followup.send(
                    "Playback changed before the announcement was ready. Please try again.", ephemeral=True)
                return
            self.announcement_message = await ctx.followup.send(
                content=announcement_content, embed=embed_message, files=files, ephemeral=False, wait=True
            )
        finally:
            for file in files:
                file.close()
                file.fp.close()

        logger.info(f"Announce command used by {ctx.user} for book: {self.bookTitle}")

    def create_announcement_embed(self, voice_channel, guild_name):
        """Create the announcement embed with current playback info"""
        now = datetime.now(tz=timeZone)
        formatted_time = now.strftime("%m-%d %H:%M:%S")

        # Calculate progress percentage
        progress_percentage = 0
        if self.bookDuration and self.bookDuration > 0:
            safe_current_time = min(self.currentTime, self.bookDuration)
            progress_percentage = (safe_current_time / self.bookDuration) * 100
            progress_percentage = round(progress_percentage, 1)
            progress_percentage = max(0, min(100, progress_percentage))

        # Format duration and current time
        formatted_duration = time_converter(self.bookDuration)
        formatted_current = time_converter(self.currentTime)

        # Dynamic status for title
        status_emoji = {
            'playing': '▶️',
            'paused': '⏸️',
            'stopped': '⏹️'
        }
        current_emoji = status_emoji.get(self.play_state, '🎧')

        # Create announcement embed
        embed_message = Embed(
            title=f"{current_emoji} {self.play_state.upper()}",
            description=f"**{self.bookTitle}**",
            color=0x3498db if self.play_state == 'playing' else (0xe67e22 if self.play_state == 'paused' else 0x95a5a6)
        )

        # Get proper chapter/episode display
        if self.isPodcast:
            current_episode = self.podcastEpisodes[self.currentEpisodeIndex]
            episode_number = current_episode.get('episode')
            position_in_list = self.currentEpisodeIndex + 1

            if episode_number is not None:
                chapter_display = f"Episode {episode_number}"
            else:
                if self.currentEpisodeIndex == 0:
                    chapter_display = "Latest Episode"
                else:
                    chapter_display = f"Episode {position_in_list}"
        else:
            chapter_display = self.currentChapterTitle

        # Add playbook information
        playback_info = (
            f"**Status:** {self.play_state.title()}\n"
            f"**Progress:** {progress_percentage}%\n"
            f"**{'Episode' if self.isPodcast else 'Chapter'}:** {chapter_display}\n"
            f"**Current Time:** {formatted_current}\n"
            f"**Total Duration:** {formatted_duration}"
        )
        embed_message.add_field(name="📖 Playback Status", value=playback_info, inline=True)

        try:
            listener_count = len(voice_channel.members) - 1 if voice_channel else 0  # L - 1 since the bot was counted previously
            channel_info = (
                f"**Channel:** {voice_channel.mention if voice_channel else 'Unknown'}\n"
                f"**Server:** {guild_name}\n"
                f"**Listeners:** {listener_count}\n"  
                f"Click channel name above to join!"
            )
            embed_message.add_field(name="🔊 Channel Info", value=channel_info, inline=True)
        except Exception:
            channel_info = (
                f"**Channel:** Voice channel unavailable\n"
                f"**Server:** {guild_name}\n"
                f"**Status:** Playback active"
            )
            embed_message.add_field(name="🔊 Channel Info", value=channel_info, inline=True)

        # Add cover image if available
        if self.cover_image:
            embed_message.set_image(url=self.cover_image)

        # Add footer
        embed_message.set_footer(text=f"Powered by Bookshelf Traveller 🕮 | {s.versionNumber}\nDisplay Last Updated: {formatted_time}")

        return embed_message

    # -----------------------------
    # Auto complete options below
    # -----------------------------
    @play_audio.autocomplete("book")
    async def search_media_auto_complete(self, ctx: discord.Interaction, current: str):
        user_input = current
        choices = []

        if user_input == "":
            try:
                # Add "Random" as the first option
                choices.append({"name": "📚 Random Book (Surprise me!)", "value": "random"})

                # Get recent sessions
                formatted_sessions_string, data = await c.bookshelf_listening_stats()
                valid_session_count = 0
                skipped_session_count = 0

                for session in data.get('recentSessions', []):
                    try:
                        # Get essential IDs
                        bookID = session.get('bookId')
                        episodeID = session.get('episodeId')
                        itemID = session.get('libraryItemId')
                        mediaType = session.get('mediaType')

                        should_skip = False

                        if mediaType == 'book':
                            if not itemID or not bookID:
                                logger.info(f"Skipping book session with missing itemID or bookID")
                                should_skip = True
                        elif mediaType == 'podcast':
                            if not itemID or not episodeID:
                                logger.info(f"Skipping podcast session with missing itemID or episodeID")
                                should_skip = True
                        else:
                            logger.info(f"Skipping session with unknown mediaType: {mediaType}")
                            should_skip = True

                        if should_skip:
                            skipped_session_count += 1
                            continue

                        # Extract metadata
                        mediaMetadata = session.get('mediaMetadata', {})
                        title = session.get('displayTitle')
                        subtitle = mediaMetadata.get('subtitle', '')
                        display_author = session.get('displayAuthor')

                        logger.debug(
                            f"Recent session: title='{title}', mediaType='{mediaType}', episodeID='{episodeID}', itemID='{itemID}'")

                        # Skip if both title and author are None (likely deleted item)
                        if title is None and display_author is None:
                            logger.info(f"Skipping session with no title or author for itemID: {itemID}")
                            skipped_session_count += 1
                            continue

                        # Log and handle None title case specifically
                        if title is None:
                            logger.info(f"Found session with None title for itemID: {itemID}, author: {display_author}")
                            title = 'Untitled Book'

                        # Apply default value for None author
                        if display_author is None:
                            logger.info(f"Found session with None author for itemID: {itemID}, title: {title}")
                            display_author = 'Unknown Author'

                        # Add media type indicator to the name for podcasts
                        if mediaType == 'podcast':
                            title = f"🎙️ {title}"  # Add podcast emoji

                        # Format name with smart truncation
                        name = f"{title} | {display_author}"
                        if len(name) > 100:
                            # First try title only
                            if len(title) <= 100:
                                name = title
                                logger.info(f"Truncated name to title only: {title}")
                            else:
                                # Try smart truncation with author
                                short_author = display_author[:20]
                                available_len = 100 - len(short_author) - 5  # Allow for "... | "
                                trimmed_title = title[:available_len] if available_len > 0 else "Untitled"
                                name = f"{trimmed_title}... | {short_author}"
                                logger.info(f"Smart truncated long title: {title} -> {trimmed_title}...")

                        # Ensure we don't exceed Discord limit
                        name = name.encode("utf-8")[:100].decode("utf-8", "ignore")

                        # Check if this is a podcast episode (has episodeId structure)
                        episode_id = session.get('episodeId')

                        if episode_id:
                            # Use the full library item ID for podcasts
                            formatted_item = {"name": name, "value": itemID}
                        else:
                            # Regular book session
                            formatted_item = {"name": name, "value": itemID}

                        # Add to choices if not already there
                        formatted_item = {"name": name, "value": itemID}

                        # Add episode_id field for podcasts
                        mediaType = session.get('mediaType')
                        if mediaType == 'podcast':
                            episode_id = session.get('episodeId')
                            if episode_id:
                                formatted_item["episode_id"] = episode_id

                        # Check for duplicates
                        if formatted_item not in choices:
                            choices.append(formatted_item)
                            valid_session_count += 1

                    except Exception as e:
                        logger.info(f"Error processing recent session: {e}")
                        skipped_session_count += 1
                        continue

                logger.info(
                    f"Recent sessions processing complete - Valid: {valid_session_count}, Skipped: {skipped_session_count}")

                if not choices or len(choices) == 1:  # Only random option
                    logger.info("No valid recent sessions found, only showing random option")
                    choices = [{"name": "📚 Random Book (Surprise me!)", "value": "random"}]

                # Add progress indicators
                choices, timed_out = await add_progress_indicators(choices)
                if timed_out:
                    logger.warning("Autocomplete progress check timed out for recent sessions")

                return [app_commands.Choice(name=choice["name"], value=choice["value"]) for choice in choices[:25]]

            except Exception as e:
                logger.error(f"Error retrieving recent sessions: {e}")
                choices = [{"name": "📚 Random Book (Surprise me!)", "value": "random"}]
                return [app_commands.Choice(name=choice["name"], value=choice["value"]) for choice in choices[:25]]

        else:
            # Handle user input search
            try:
                # Add the random option if typing something that could be "random"
                if user_input == "random":
                    choices.append({"name": "📚 Random Book (Surprise me!)", "value": "random"})

                libraries = await c.bookshelf_libraries()
                valid_libraries = []
                found_titles = []

                # Get valid libraries
                for name, (library_id, audiobooks_only) in libraries.items():
                    valid_libraries.append({"id": library_id, "name": name})
                    logger.debug(f"Valid Library Found: {name} | {library_id}")

                # Search across all libraries, accumulating results
                for lib_id in valid_libraries:
                    library_iD = lib_id.get('id')
                    logger.debug(f"Searching library: {lib_id.get('name')} | {library_iD}")

                    try:
                        limit = 10
                        endpoint = f"/libraries/{library_iD}/search"
                        params = f"&q={user_input}&limit={limit}"
                        r = await c.bookshelf_conn(endpoint=endpoint, GET=True, params=params)

                        if r.status_code == 200:
                            data = r.json()

                            book_dataset = data.get('book', [])
                            podcast_dataset = data.get('podcast', [])

                            logger.info(
                                f"Library {lib_id.get('name')} search results: {len(book_dataset)} books, {len(podcast_dataset)} podcasts")

                            # Process books
                            for book in book_dataset:
                                try:
                                    authors_list = []
                                    title = book['libraryItem']['media']['metadata']['title']
                                    authors_raw = book['libraryItem']['media']['metadata'].get('authors', [])

                                    for author in authors_raw:
                                        name = author.get('name')
                                        if name:
                                            authors_list.append(name)

                                    author = ', '.join(authors_list) if authors_list else 'Unknown Author'
                                    book_id = book['libraryItem']['id']

                                    # Add to list if not already present (avoid duplicates)
                                    new_item = {'id': book_id, 'title': title, 'author': author}
                                    if not any(item['id'] == book_id for item in found_titles):
                                        found_titles.append(new_item)
                                        logger.debug(f"Added book: {title}")
                                except Exception as e:
                                    logger.warning(f"Error processing book result: {e}")

                            # Process podcasts
                            for podcast in podcast_dataset:
                                try:
                                    title = podcast['libraryItem']['media']['metadata']['title']
                                    # Podcasts have different author structure
                                    podcast_metadata = podcast['libraryItem']['media']['metadata']
                                    author = podcast_metadata.get('author', 'Unknown Author')
                                    if not author or author == 'Unknown Author':
                                        author = podcast_metadata.get('feedAuthor', 'Unknown Author')

                                    book_id = podcast['libraryItem']['id']

                                    # Add podcast emoji to distinguish in search
                                    title_with_emoji = f"🎙️ {title}"

                                    # Add to list if not already present (avoid duplicates)
                                    new_item = {'id': book_id, 'title': title_with_emoji, 'author': author}
                                    if not any(item['id'] == book_id for item in found_titles):
                                        found_titles.append(new_item)
                                        logger.debug(f"Added podcast: {title}")
                                except Exception as e:
                                    logger.warning(f"Error processing podcast result: {e}")

                        else:
                            logger.warning("Autocomplete search for library %s returned HTTP %s",
                                           library_iD, r.status_code)
                    except Exception as e:
                        logger.error("Autocomplete search for library %s failed: %s", library_iD, type(e).__name__)
                        continue  # Continue to next library even if this one fails

                # Process all found titles into choices for autocomplete
                for book in found_titles:
                    book_title = book.get('title', 'Unknown').strip()
                    author = book.get('author', 'Unknown').strip()
                    book_id = book.get('id')

                    if not book_id:
                        continue

                    # Handle None values
                    if book_title is None:
                        book_title = 'Untitled Book'
                    if author is None:
                        author = 'Unknown Author'

                    name = f"{book_title} | {author}"
                    if not name.strip():
                        name = "Untitled Book"

                    if len(name) > 100:
                        short_author = author[:20]
                        available_len = 100 - len(short_author) - 3
                        trimmed_title = book_title[:available_len] if available_len > 0 else "Untitled"
                        name = f"{trimmed_title}... | {short_author}"

                    name = name.encode("utf-8")[:100].decode("utf-8", "ignore")

                    if 1 <= len(name) <= 100:
                        choices.append({"name": name, "value": f"{book_id}"})

                # Add progress indicators
                choices, timed_out = await add_progress_indicators(choices)
                if timed_out:
                    logger.warning("Autocomplete progress check timed out for search results")

            except Exception as e:
                logger.error("Play autocomplete failed: %s", type(e).__name__)
            return [app_commands.Choice(name=choice["name"], value=choice["value"]) for choice in choices[:25]]

    @change_chapter.autocomplete("option")
    async def chapter_option_autocomplete(self, ctx: discord.Interaction, current: str):
        choices = [
            {"name": "next", "value": "next"},
            {"name": "previous", "value": "previous"}
        ]

        # Add chapter numbers if we have chapter data
        if hasattr(self, 'chapterArray') and self.chapterArray:
            chapter_count = len(self.chapterArray)

            # Add current chapter info if available
            current_chapter_info = ""
            if hasattr(self, 'currentChapter') and self.currentChapter:
                try:
                    current_index = next((i for i, ch in enumerate(self.chapterArray)
                                          if ch.get('id') == self.currentChapter.get('id')), None)
                    if current_index is not None:
                        current_chapter_info = f" (Currently: {current_index + 1})"
                except:
                    pass

            # Add some chapter number options
            choices.extend([
                {"name": f"Chapter 1 - {self.chapterArray[0].get('title', 'Unknown')[:30]}", "value": "1"},
            ])

            # Add middle chapter if book has many chapters
            if chapter_count > 10:
                mid_chapter = chapter_count // 2
                mid_title = self.chapterArray[mid_chapter - 1].get('title', 'Unknown')[:30]
                choices.append({"name": f"Chapter {mid_chapter} - {mid_title}", "value": str(mid_chapter)})

            # Add last chapter
            if chapter_count > 1:
                last_title = self.chapterArray[-1].get('title', 'Unknown')[:30]
                choices.append({"name": f"Chapter {chapter_count} - {last_title}", "value": str(chapter_count)})

            # Add info about total chapters
            choices.append({"name": f"📖 This book has {chapter_count} chapters{current_chapter_info}", "value": "info"})

        return [app_commands.Choice(name=choice["name"], value=choice["value"]) for choice in choices[:25]]

    # Series Functions ---------------------------

    async def get_series_info(self, item_id: str):
        """
        Fetch series information for a given book.
        Returns: (series_data, series_books_list) or (None, None) if not in series
        """
        try:
            # Get book details to find series info
            book_details = await c.bookshelf_get_item_details(item_id)
            series_info = book_details.get('series', '')

            if not series_info:
                logger.debug(f"Book {item_id} is not part of a series")
                return None, None

            # Extract series name from the formatted string "Series Name, Book X"
            series_name = series_info.split(',')[0].strip() if ',' in series_info else series_info
            logger.info(f"Searching for all books in series: '{series_name}'")

            series_id, library_id, books = await c.bookshelf_get_series_id(series_name)

            if not series_id:
                logger.warning(f"Could not find series ID for '{series_name}'")
                return None, None

            if not books:
                logger.warning(f"No books found in series '{series_name}'")
                return None, None

            # Process books into our format
            series_books = []
            for book in books:
                book_metadata = book.get('media', {}).get('metadata', {})
                book_series = book_metadata.get('series', [])

                # Find the sequence for this specific series
                sequence = 0
                for book_series_entry in book_series:
                    if book_series_entry.get('name', '').strip().lower() == series_name.lower():
                        try:
                            sequence = float(book_series_entry.get('sequence', '0'))
                        except (ValueError, TypeError):
                            sequence = 0
                        break

                book_item = {
                    'id': book.get('id'),
                    'title': book_metadata.get('title', ''),
                    'sequence': sequence,
                    'series_name': series_name
                }

                series_books.append(book_item)
                logger.debug(f"Added to series: {book_item['title']} (seq: {sequence})")

            # Sort books by sequence number
            series_books.sort(key=lambda x: x['sequence'])

            series_data = {
                'name': series_name,
                'total_books': len(series_books)
            }

            logger.info(f"Found series '{series_name}' with {len(series_books)} books")
            return series_data, series_books

        except Exception as e:
            logger.error(f"Error getting series info for {item_id}: {e}")
            return None, None

    async def setup_series_context(self, item_id: str):
        """Setup series information for the current book"""
        series_data, series_books = await self.get_series_info(item_id)

        if series_data and series_books:
            self.currentSeries = series_data
            self.seriesList = [book['id'] for book in series_books]

            # Find current book's position in series
            try:
                self.seriesIndex = self.seriesList.index(item_id)
                self.isFirstBookInSeries = self.seriesIndex == 0
                self.isLastBookInSeries = self.seriesIndex == len(self.seriesList) - 1

                # Cache series book data for dropdown
                await self._cache_series_book_data()

                logger.info(f"Book {self.seriesIndex + 1}/{len(self.seriesList)} in series '{series_data['name']}'")
                return True
            except ValueError:
                logger.warning(f"Current book {item_id} not found in series list")
                return False
        else:
            # Reset series context if book is not in a series
            self.currentSeries = None
            self.seriesList = []
            self.seriesIndex = None
            self.isFirstBookInSeries = False
            self.isLastBookInSeries = False
            self.seriesBookCache = {}
            return False

    async def move_to_series_book(self, direction=None, target_index=None):
        """
        Move to another book in the series - supports both direction and index patterns

        Args:
            direction: "next" or "previous" for sequential navigation (optional)
            target_index: Specific index to jump to for menu selection (optional)

        Note: Provide either direction OR target_index, not both

        Returns:
            bool: True if successful, False if failed or at series boundary
        """
        if not self.seriesList or self.seriesIndex is None:
            logger.warning(f"No series context available for {direction} book")
            return False

        # Determine target index based on input pattern
        if direction is not None and target_index is None:
            # Direction-based navigation
            if direction == "next":
                if self.seriesIndex >= len(self.seriesList) - 1:
                    logger.info("Already at the last book in series")
                    return False
                new_index = self.seriesIndex + 1
            elif direction == "previous":
                if self.seriesIndex <= 0:
                    logger.info("Already at the first book in series")
                    return False
                new_index = self.seriesIndex - 1
            else:
                logger.error(f"Invalid direction: {direction}")
                return False
        elif target_index is not None and direction is None:
            # Index-based navigation for menu selection
            if target_index < 0 or target_index >= len(self.seriesList):
                logger.warning(f"Series book index {target_index} out of range (0-{len(self.seriesList) - 1})")
                return False
            new_index = target_index
        else:
            logger.error("Must provide either direction OR target_index, not both or neither")
            return False

        target_book_id = self.seriesList[new_index]
        logger.info(f"Moving to series book at index {new_index}: {target_book_id}")

        try:
            # Determine start time based on navigation type
            if direction == "next":
                # Check if the target book is finished - if so, start from beginning
                # Otherwise, let build_session respect the server's current position
                try:
                    progress_data = await c.bookshelf_item_progress(target_book_id)
                    is_finished = progress_data.get('finished', 'False') == 'True'

                    if is_finished:
                        start_time = 0.0
                        logger.info(f"Target book {target_book_id} is finished - starting from beginning")
                    else:
                        start_time = None  # Let build_session use server's current position
                        logger.info(f"Target book {target_book_id} not finished - will respect server position")

                except Exception as e:
                    logger.warning(f"Error checking next book progress, defaulting to server position: {e}")
                    start_time = None  # Let build_session decide

            elif direction == "previous":
                # For previous books, check if we have stored progress or if it's finished
                try:
                    progress_data = await c.bookshelf_item_progress(target_book_id)
                    is_finished = progress_data.get('finished', 'False') == 'True'

                    if is_finished:
                        start_time = 0.0
                        logger.info(f"Target book {target_book_id} is finished - starting from beginning")
                    elif target_book_id == self.previousBookID and self.previousBookTime:
                        start_time = self.previousBookTime
                        logger.info(f"Resuming previous book at {start_time}s")
                    else:
                        start_time = 0.0
                        logger.info(f"No stored progress for previous book - starting from beginning")

                except Exception as e:
                    logger.warning(f"Error checking book progress, defaulting to beginning: {e}")
                    start_time = 0.0
            else:
                # For direct index navigation, respect server position
                start_time = None
                logger.debug(f"Direct index navigation - respecting server position")

            # Stop current session
            if self.session_update.is_running():
                self.session_update.stop()
            await c.bookshelf_close_session(self.sessionID)

            # Build session for target book
            audio, currentTime, sessionID, bookTitle, bookDuration = await self.build_session(
                item_id=target_book_id,
                start_time=start_time
            )

            # Update series position
            self.seriesIndex = new_index
            self.isFirstBookInSeries = self.seriesIndex == 0
            self.isLastBookInSeries = self.seriesIndex == len(self.seriesList) - 1

            # Update audio state
            self.audioObj = audio
            self.currentTime = currentTime
            self.bookItemID = target_book_id
            self.bookTitle = bookTitle
            self.bookDuration = bookDuration
            self.play_state = 'playing'
            self.nextTime = None

            # Set up chapter info for target book
            current_chapter, chapter_array, bookFinished, isPodcast = await c.bookshelf_get_current_chapter(
                target_book_id, start_time)
            self.currentChapter = current_chapter
            self.chapterArray = chapter_array

            if current_chapter and chapter_array and len(chapter_array) > 0:
                self.currentChapterTitle = current_chapter.get('title', 'Chapter 1')
            else:
                self.currentChapterTitle = 'No Chapters'

            self.isPodcast = isPodcast
            self.bookFinished = False

            # Discard artwork from the previous item.
            self.cover_image = ''

            self._start_session_update()
            return True

        except Exception as e:
            logger.error(f"Error moving to {direction} book in series: {e}")
            return False

    # Podcast Functions ---------------------------

    def setup_podcast_context(self, episodes, episode_index):
        self.podcastEpisodes = episodes
        self.currentEpisodeIndex = episode_index
        self.totalEpisodes = len(episodes)
        self.isFirstEpisode = episode_index == 0
        self.isLastEpisode = episode_index == len(episodes) - 1
        self.currentEpisodeTitle = episodes[episode_index].get('title', 'Unknown Episode')

    async def move_to_podcast_episode(self, target_index=None, relative_move=None):
        """
        Move to an episode by absolute index or relative movement.

        Args:
            target_index: Absolute episode index (0-based) to navigate to
            relative_move: Relative movement (+1 for next, -1 for previous)

        Note: Provide either target_index OR relative_move, not both

        Returns:
            bool: True if successful, False if failed or at episode boundary
        """
        if not self.podcastEpisodes or self.currentEpisodeIndex is None:
            logger.warning("No podcast context available")
            return False

        # Calculate target index based on input
        if target_index is not None:
            new_index = target_index
            operation_desc = f"episode {target_index + 1}"
        elif relative_move is not None:
            if relative_move == 1:  # next
                if self.currentEpisodeIndex >= len(self.podcastEpisodes) - 1:
                    logger.info("Already at the last episode")
                    return False
                new_index = self.currentEpisodeIndex + 1
                operation_desc = "next episode"
            elif relative_move == -1:  # previous
                if self.currentEpisodeIndex <= 0:
                    logger.info("Already at the first episode")
                    return False
                new_index = self.currentEpisodeIndex - 1
                operation_desc = "previous episode"
            else:
                logger.error(f"Invalid relative_move: {relative_move}")
                return False
        else:
            logger.error("Must provide either target_index or relative_move")
            return False

        # Validate the target index
        if new_index < 0 or new_index >= len(self.podcastEpisodes):
            logger.warning(f"Episode index {new_index} out of range (0-{len(self.podcastEpisodes) - 1})")
            return False

        target_episode = self.podcastEpisodes[new_index]
        target_episode_id = target_episode.get('id')
        logger.info(f"Moving to {operation_desc}: {target_episode.get('title')}")

        try:
            if not target_episode_id:
                return False
            session_id = self.sessionID
            episodes = await c.bookshelf_get_podcast_episodes(self.bookItemID)
            if self.sessionID != session_id:
                return False
            matches = [i for i, episode in enumerate(episodes or [])
                       if episode.get('id') == target_episode_id]
            if len(matches) != 1:
                logger.warning("Selected episode is missing or ambiguous in the updated feed")
                return False
            new_index = matches[0]
            target_episode = episodes[new_index]

            if self.voice_state and self.play_state == 'playing':
                self.voice_state.stop()
            # Stop current session
            if self.session_update.is_running():
                self.session_update.stop()
            await c.bookshelf_close_session(self.sessionID)

            # Build session for target episode - respects server position like series books
            audio, currentTime, sessionID, episodeTitle, episodeDuration = await self.build_session(
                item_id=self.bookItemID,
                episode_index=new_index,
                episodes=episodes
            )
            self.setup_podcast_context(episodes, new_index)

            # Update audio state
            self.audioObj = audio
            self.currentTime = currentTime
            self.sessionID = sessionID
            self.bookTitle = episodeTitle  # Update title to episode title
            self.bookDuration = episodeDuration
            self.play_state = 'playing'
            self.nextTime = None

            # Clear chapter info (podcasts don't have chapters)
            self.currentChapter = None
            self.chapterArray = None

            # Set proper episode title for currentChapterTitle
            episode_number = target_episode.get('episode')
            position_in_list = new_index + 1

            if episode_number is not None:
                self.currentChapterTitle = f"Episode {episode_number}"
            else:
                if new_index == 0:
                    self.currentChapterTitle = "Latest Episode"
                else:
                    self.currentChapterTitle = f"Episode {position_in_list}"

            # Update episode title

            # Protected artwork is supplied by the attachment owner.
            self.cover_image = ''

            self._start_session_update()
            return True

        except Exception as e:
            logger.error(f"Error moving to {operation_desc}: {e}")
            return False

    # Component Callbacks Functions------------------

    def _bind_playback_view(self, view):
        """Route this View's actual children to existing guarded handlers."""
        handlers = {
            "pause_audio_button": self.callback_pause_button,
            "play_audio_button": self.callback_play_button,
            "repeat_button": self.callback_repeat_button,
            "next_chapter_button": self.callback_next_chapter_button,
            "previous_chapter_button": self.callback_previous_chapter_button,
            "stop_audio_button": self.callback_stop_button,
            "next_book_button": self.callback_next_book_button,
            "previous_book_button": self.callback_previous_book_button,
            "toggle_series_auto_button": self.callback_toggle_series_auto_button,
            "next_episode_button": self.callback_next_episode_button,
            "previous_episode_button": self.callback_previous_episode_button,
            "toggle_podcast_auto_button": self.callback_toggle_podcast_auto_button,
            "series_select_menu": self.series_select_callback,
            "episode_select_menu": self.episode_select_callback,
            "volume_up_button": self.callback_volume_up_button,
            "volume_down_button": self.callback_volume_down_button,
            "forward_button": self.callback_forward_button,
            "rewind_button": self.callback_rewind_button,
            "forward_button_large": self.callback_forward_button_large,
            "rewind_button_large": self.callback_rewind_button_large,
        }
        for child in view.children:
            child.callback = handlers[child.custom_id]
        return view

    async def cog_unload(self):
        self._playback_generation += 1
        self._pause_generation += 1
        pending = []
        for loop in (self.session_update, self.auto_kill_session):
            task = loop.get_task()
            loop.cancel()
            if task is not None and task is not asyncio.current_task():
                pending.append(task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def get_current_playback_buttons(self):
        """Get the current playback buttons based on current state"""
        logger.debug(f"get_current_playback_buttons called: seriesIndex={getattr(self, 'seriesIndex', None)}")

        # First check for chapters
        has_chapters = False
        if not self.isPodcast:  # Only books can have chapters
            has_chapters = bool(
                self.currentChapter and
                self.chapterArray and
                len(self.chapterArray) > 1
            )

        # Generate dropdown options
        episode_options = None
        series_options = None

        if self.isPodcast:
            # Generate episode options
            episode_options = self._create_episode_options()
            logger.debug(f"Generated {len(episode_options) if episode_options else 0} episode options")

            # Podcasts get episode navigation
            return self._bind_playback_view(get_playback_view(
                play_state=self.play_state,
                repeat_enabled=self.repeat_enabled,
                is_podcast=True,
                has_chapters=False,  # Podcasts never have chapters
                is_series=False,  # Podcasts don't use series navigation
                is_first_episode=self.isFirstEpisode,
                is_last_episode=self.isLastEpisode,
                podcast_autoplay=self.podcastAutoplay,
                episode_options=episode_options
            ))
        else:
            # Books get series navigation
            is_series = bool(self.currentSeries and len(self.seriesList) > 1)

            if is_series:
                # Generate series options
                series_options = self._create_series_options()
                logger.debug(f"Generated {len(series_options) if series_options else 0} series options")

            return self._bind_playback_view(get_playback_view(
                play_state=self.play_state,
                repeat_enabled=self.repeat_enabled,
                is_podcast=False,
                has_chapters=has_chapters,
                is_series=is_series,
                is_first_book=self.isFirstBookInSeries,
                is_last_book=self.isLastBookInSeries,
                series_autoplay=self.seriesAutoplay,
                series_options=series_options
            ))

    async def update_callback_embed(self, ctx, update_buttons=True, stop_auto_kill=False):
        """
        Update playback embed for component callbacks with proper chapter/episode display
    
        Args:
            ctx: Component context
            update_buttons: Whether to update the button components as well
            stop_auto_kill: Whether to stop the auto-kill session task
        """
        # Get proper display title
        if self.isPodcast:
            current_episode = self.podcastEpisodes[self.currentEpisodeIndex]
            episode_number = current_episode.get('episode')
            position_in_list = self.currentEpisodeIndex + 1

            if episode_number is not None:
                display_chapter = f"Episode {episode_number}"
            else:
                if self.currentEpisodeIndex == 0:
                    display_chapter = "Latest Episode"
                else:
                    display_chapter = f"Episode {position_in_list}"
        else:
            display_chapter = self.currentChapterTitle

        # Generate embed
        embed_message = self.modified_message(color=ctx.user.accent_color, chapter=display_chapter)

        # Stop auto kill session task if requested
        if stop_auto_kill and self.auto_kill_session.is_running():
            logger.info("Stopping auto kill session backend task.")
            self.auto_kill_session.stop()

        message = ctx.message
        attachments = await cover_attachments(
            self.bookItemID, embed_message, message.attachments if message else (),
            fetch_missing=False)
        if update_buttons:
            await (ctx.edit_original_response if ctx.response.is_done() else ctx.response.edit_message)(
                embed=embed_message, attachments=attachments, view=self.get_current_playback_buttons())
        else:
            await (ctx.edit_original_response if ctx.response.is_done() else ctx.response.edit_message)(
                embed=embed_message, attachments=attachments)

    async def shared_seek_callback(self, ctx: discord.Interaction, seek_amount: float, is_forward: bool):
        """
        Shared logic for all seek component callbacks.
    
        Parameters:
        - ctx: discord.Interaction from the button callback
        - seek_amount: Number of seconds to seek (positive value)
        - is_forward: True for forward seeking, False for rewinding
        """
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if not getattr(self, "voice_state", None):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)
            return

        if not ctx.response.is_done():
            await ctx.response.defer(thinking=False)
        self.voice_state.stop()

        # Use the unified method for seeking
        result = await self.shared_seek(seek_amount, is_forward=is_forward)

        if result is None:  # Book completed
            await (ctx.edit_original_response if ctx.response.is_done() else ctx.response.edit_message)(content="📚 Book completed!")
            return

        # Update UI
        await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)
        self.voice_adapter.play(self.active_guild_id, self.audioObj)

    def _create_media_options(self, media_type="series"):
        """
        Common function to create selection menus for both series and episodes
    
        Args:
            media_type: "series" or "episode"
    
        Returns:
            list: SelectOption objects for the dropdown
        """
        options = []

        if media_type == "series":
            if not self.currentSeries or not self.seriesList:
                return None

            media_list = self.seriesList
            current_index = self.seriesIndex
            cached_data = getattr(self, 'seriesBookCache', {})  # We'll need to add this cache

        elif media_type == "episode":
            if not self.isPodcast or not self.podcastEpisodes:
                return None

            media_list = self.podcastEpisodes
            current_index = self.currentEpisodeIndex
            cached_data = None  # Episodes have all data already
        else:
            return None

        options = []

        for index, item in enumerate(media_list):
            if media_type == "series":
                # Series book handling
                book_id = item  # seriesList contains book IDs

                # Use cached data if available, otherwise use basic info
                if book_id in cached_data:
                    title = cached_data[book_id].get('title', 'Unknown Book')
                    author = cached_data[book_id].get('author', 'Unknown Author')
                else:
                    # Fallback if not cached
                    if index == current_index:
                        title = self.bookTitle
                        author = "Current Book"
                    else:
                        title = "Unknown Book"
                        author = "Unknown Author"

                display_prefix = f"Book {index + 1}"
                extra_info = author

            else:
                # Episode handling
                episode = item  # podcastEpisodes contains episode objects
                title = episode.get('title', 'Unknown Episode')
                episode_number = episode.get('episode')

                # Get Duration
                audio_file = episode.get('audioFile', {})
                episode_duration = audio_file.get('duration', 0) if audio_file else 0

                # Format duration
                if episode_duration and episode_duration > 0:
                    from audio import time_converter
                    extra_info = time_converter(int(episode_duration))
                else:
                    extra_info = "Unknown Duration"

                # Create episode display prefix
                position_in_list = index + 1
                if episode_number is not None:
                    display_prefix = f"Episode {episode_number}"
                else:
                    if index == 0:
                        display_prefix = "Latest Episode"
                    else:
                        display_prefix = f"Episode {position_in_list}"

            # Mark current item
            is_current = index == current_index

            if media_type == "episode":
                # For episodes: use episode title as label, episode number + duration as description
                display_title = title
                if len(display_title) > 100:
                    display_title = display_title[:97] + "..."

                label = display_title
                if is_current:
                    label = f"⭐ {label}"

                if episode_number is not None:
                    description = f"Episode {episode_number} • {extra_info}"
                else:
                    if index == 0:
                        description = f"Latest Episode • {extra_info}"
                    else:
                        description = f"Episode {index + 1} • {extra_info}"
            else:
                # For series: use book number + title as label, author + duration as description
                display_title = title
                book_number = index + 1

                # Format as "Book # - Title"
                full_label = f"Book {book_number} - {display_title}"
                if len(full_label) > 100:
                    # Truncate the title part if too long
                    available_length = 100 - len(f"Book {book_number} - ") - 3
                    display_title = display_title[:available_length] + "..."
                    full_label = f"Book {book_number} - {display_title}"

                label = full_label
                if is_current:
                    label = f"⭐ {label}"

                # Get book duration from cached data if available
                book_id = item
                book_duration = ""
                if book_id in cached_data and 'duration' in cached_data[book_id]:
                    from audio import time_converter
                    duration_seconds = cached_data[book_id]['duration']
                    book_duration = f" • {time_converter(int(duration_seconds))}"

                description = f"{extra_info}{book_duration}"

            # Ensure label isn't too long (Discord limit is 100 chars)
            if len(label) > 100:
                label = label[:97] + "..."

            options.append(SelectOption(
                label=label,
                value=str(index),
                description=description,
            ))

        # Discord select menus are limited to 25 options
        if len(options) > 25:
            current_idx = current_index if current_index is not None else 0

            # Show items around current selection
            start_idx = max(0, current_idx - 12)  # 12 before + 1 current + 12 after = 25
            end_idx = min(len(options), start_idx + 25)

            # If we're near the end, adjust start to show last 25 items
            if end_idx - start_idx < 25:
                start_idx = max(0, end_idx - 25)

            options = options[start_idx:end_idx]

        return options

    def _create_episode_options(self):
        """Create episode dropdown options"""
        return self._create_media_options("episode")

    def _create_series_options(self):
        """Create series book dropdown options"""
        return self._create_media_options("series")

    async def _cache_series_book_data(self):
        """Cache book titles and authors for series dropdown"""
        if not self.currentSeries or not self.seriesList:
            return

        self.seriesBookCache = {}

        for book_id in self.seriesList:
            try:
                book_details = await c.bookshelf_get_item_details(book_id)
                self.seriesBookCache[book_id] = {
                    'title': book_details.get('title', 'Unknown Book'),
                    'author': book_details.get('author', 'Unknown Author'),
                    'duration': book_details.get('duration', 0)
                }
            except Exception as e:
                logger.error(f"Error caching series book data for {book_id}: {e}")
                self.seriesBookCache[book_id] = {
                    'title': 'Unknown Book',
                    'author': 'Unknown Author',
                    'duration': 0
                }

    async def handle_media_selection(self, ctx, media_type="series"):
        """
        Common function to handle selection from both series and episode menus
    
        Args:
            ctx: discord.Interaction
            media_type: "series" or "episode"
        """
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        try:
            selected_value = ctx.data["values"][0]
            target_index = int(selected_value)

            # Validate selection based on media type
            if media_type == "series":
                if not self.currentSeries or not self.seriesList:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No series information available.", ephemeral=True)
                    return

                if target_index == self.seriesIndex:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("This book is already playing!", ephemeral=True)
                    return

                if target_index < 0 or target_index >= len(self.seriesList):
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Invalid book selection.", ephemeral=True)
                    return

                # Get target info
                target_id = self.seriesList[target_index]
                target_details = await c.bookshelf_get_item_details(target_id)
                target_name = target_details.get('title', 'Unknown Book')
                display_name = f"Book {target_index + 1}: {target_name}"

            else:  # episode
                if not self.isPodcast or not self.podcastEpisodes:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No podcast episode information available.", ephemeral=True)
                    return

                if target_index == self.currentEpisodeIndex:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("This episode is already playing!", ephemeral=True)
                    return

                if target_index < 0 or target_index >= len(self.podcastEpisodes):
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Invalid episode selection.", ephemeral=True)
                    return

                # Get target info
                target_episode = self.podcastEpisodes[target_index]
                target_name = target_episode.get('title', 'Unknown Episode')
                episode_number = target_episode.get('episode')

                if episode_number is not None:
                    display_name = f"Episode {episode_number}: {target_name}"
                else:
                    if target_index == 0:
                        display_name = f"Latest Episode: {target_name}"
                    else:
                        display_name = f"Episode {target_index + 1}: {target_name}"

            # Stop current playback
            if media_type == 'series' and self.voice_state and self.play_state == 'playing':
                self.voice_state.stop()

            # Move to selected media
            if media_type == "series":
                # Store current position before moving
                self.previousBookID = self.bookItemID
                self.previousBookTime = self.currentTime

                success = await self.move_to_series_book(target_index=target_index)
            else:  # episode
                success = await self.move_to_podcast_episode(target_index=target_index)

            if success:
                logger.info(f"Successfully switched to {display_name}")
                logger.debug(f"Updated series state: seriesIndex={self.seriesIndex}, bookTitle='{self.bookTitle}'")

                # Update UI
                await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)

                # Start new playback
                if getattr(self, "voice_state", None):
                    self.voice_adapter.play(self.active_guild_id, self.audioObj)

                logger.info(f"Successfully switched to {display_name}")

            else:
                media_name = "book" if media_type == "series" else "episode"
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"Failed to switch to selected {media_name}.", ephemeral=True)

        except Exception as e:
            logger.error(f"Error selecting {media_type}: {e}")
            media_name = "book" if media_type == "series" else "episode"
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"Error switching {media_name}s. Please try again.", ephemeral=True)

    # Component Callbacks ---------------------------

    async def callback_pause_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if getattr(self, "voice_state", None):
            logger.info('Pausing Playback!')
            self.play_state = 'paused'
            self.voice_state.pause()
            self.session_update.stop()
            logger.warning("Auto session kill task running... Checking for inactive session in 5 minutes!")

            self._start_inactivity_timer()

            await self.update_callback_embed(ctx, update_buttons=True)

    async def callback_play_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if getattr(self, "voice_state", None):
            logger.info('Resuming Playback!')
            self.play_state = 'playing'
            self.voice_state.resume()
            self._start_session_update()

            # Stop auto kill session task
            if self.auto_kill_session.is_running():
                logger.info("Stopping auto kill session backend task.")
                self.auto_kill_session.stop()

            await self.update_callback_embed(ctx, update_buttons=True)

    async def callback_repeat_button(self, ctx: discord.Interaction):
        """Toggle repeat mode on/off"""
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        self.repeat_enabled = not self.repeat_enabled
        await self.update_callback_embed(ctx, update_buttons=True)

    async def callback_next_chapter_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if getattr(self, "voice_state", None):
            # Check if chapter data exists before attempting navigation
            if not self.currentChapter or not self.chapterArray:
                logger.warning("No chapter data available for this book. Cannot navigate chapters.")
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(
                    content="This book doesn't have chapter information. Chapter navigation is not available.",
                    ephemeral=True)
                return  # Return early without stopping playback

            if not ctx.response.is_done():
                await ctx.response.defer(thinking=False)

            # Stop current playback
            self.voice_state.stop()

            # Check if we're on the last chapter before moving
            current_index = next((i for i, ch in enumerate(self.chapterArray)
                                  if ch.get('id') == self.currentChapter.get('id')), 0)
            is_last_chapter = current_index >= len(self.chapterArray) - 1

            await self.move_chapter(relative_move=1)

            # Check if session was cleaned up (book completed)
            session_was_cleaned_up = not self.sessionID

            if self.found_next_chapter:
                # Normal successful navigation or restart
                await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)
                self.voice_adapter.play(self.active_guild_id, self.audioObj)
            elif session_was_cleaned_up and is_last_chapter:
                await (ctx.edit_original_response if ctx.response.is_done() else ctx.response.edit_message)(content="📚 Book completed!")
            else:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Failed to navigate to next chapter.", ephemeral=True)
                # Restart playback since we stopped it
                if self.voice_state and self.voice_state.channel:
                    self.voice_adapter.play(self.active_guild_id, self.audioObj)

            # Reset variable
            self.found_next_chapter = False
            self.newChapterTitle = ''
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)

    async def callback_previous_chapter_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if getattr(self, "voice_state", None):
            # Check if chapter data exists before attempting navigation
            if not self.currentChapter or not self.chapterArray:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(
                    content="This book doesn't have chapter information. Chapter navigation is not available.",
                    ephemeral=True)
                return  # Return early without stopping playback

            if not ctx.response.is_done():
                await ctx.response.defer(thinking=False)

            self.voice_state.stop()

            # Find previous chapter
            await self.move_chapter(relative_move=-1)

            # Check if move_chapter succeeded before proceeding
            if self.found_next_chapter:
                await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)
                self.voice_state.stop()
                self.voice_adapter.play(self.active_guild_id, self.audioObj)
            else:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Failed to navigate to previous chapter.", ephemeral=True)
                if self.voice_state and self.voice_state.channel:
                    self.voice_adapter.play(self.active_guild_id, self.audioObj)

            # Reset Variable
            self.found_next_chapter = False
            self.newChapterTitle = ''
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)

    async def callback_stop_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if getattr(self, "voice_state", None):
            await (ctx.edit_original_response if ctx.response.is_done() else ctx.response.edit_message)(view=None)
            await ctx.delete_original_response()
            await self.cleanup_session("manual stop button")

    async def callback_next_book_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if not getattr(self, "voice_state", None):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)
            return

        if not self.currentSeries:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Current book is not part of a series.", ephemeral=True)
            return

        if not ctx.response.is_done():
            await ctx.response.defer(thinking=False)

        # Stop current playback
        if self.play_state == 'playing':
            self.voice_state.stop()

        # Store current position before moving
        self.previousBookID = self.bookItemID
        self.previousBookTime = self.currentTime

        # Move to next book
        success = await self.move_to_series_book("next")

        if success:
            await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)
            self.voice_adapter.play(self.active_guild_id, self.audioObj)
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Failed to move to next book in series.", ephemeral=True)

    async def callback_previous_book_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if not getattr(self, "voice_state", None):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)
            return

        if not self.currentSeries:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Current book is not part of a series.", ephemeral=True)
            return

        if not ctx.response.is_done():
            await ctx.response.defer(thinking=False)

        # Stop current playback
        if self.play_state == 'playing':
            self.voice_state.stop()

        # Move to previous book
        success = await self.move_to_series_book("previous")

        if success:
            # Update UI
            await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)
            self.voice_adapter.play(self.active_guild_id, self.audioObj)
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Failed to move to previous book in series.", ephemeral=True)

    async def callback_toggle_series_auto_button(self, ctx: discord.Interaction):
        """Toggle series auto-progression mode"""
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return
        status = "enabled" if self.seriesAutoplay else "disabled"

        # Update UI
        self.seriesAutoplay = not self.seriesAutoplay
        await self.update_callback_embed(ctx, update_buttons=True)

    async def callback_next_episode_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if not getattr(self, "voice_state", None):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)
            return

        if not self.isPodcast:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Current item is not a podcast.", ephemeral=True)
            return

        if not ctx.response.is_done():
            await ctx.response.defer(thinking=False)

        # Move to next episode
        success = await self.move_to_podcast_episode(relative_move=1)

        if success:
            # Update UI
            await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)
            self.voice_adapter.play(self.active_guild_id, self.audioObj)
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Failed to move to next episode.", ephemeral=True)

    async def callback_previous_episode_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if not getattr(self, "voice_state", None):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Bot or author isn't connected to channel, aborting.", ephemeral=True)
            return

        if not self.isPodcast:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Current item is not a podcast.", ephemeral=True)
            return

        if not ctx.response.is_done():
            await ctx.response.defer(thinking=False)

        # Move to previous episode
        success = await self.move_to_podcast_episode(relative_move=-1)

        if success:
            await self.update_callback_embed(ctx, update_buttons=True, stop_auto_kill=True)
            self.voice_adapter.play(self.active_guild_id, self.audioObj)
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(content="Failed to move to previous episode.", ephemeral=True)

    async def callback_toggle_podcast_auto_button(self, ctx: discord.Interaction):
        """Toggle episode auto-progression mode for podcasts"""
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        # Update UI
        self.podcastAutoplay = not self.podcastAutoplay
        await self.update_callback_embed(ctx, update_buttons=True)

    async def series_select_callback(self, ctx: discord.Interaction):
        """Handle book selection from the series dropdown"""
        await self.handle_media_selection(ctx, media_type="series")

    async def episode_select_callback(self, ctx: discord.Interaction):
        """Handle episode selection from the episode dropdown"""
        await self.handle_media_selection(ctx, media_type="episode")

    async def callback_volume_up_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if self.voice_state and ctx.user.voice:
            adjustment = 0.1
            # Update Audio OBJ
            audio = self.audioObj
            self.volume = audio.volume
            audio.volume = min(1.0, self.volume + adjustment)
            self.volume = audio.volume

            # Update UI
            await self.update_callback_embed(ctx, update_buttons=False)
            logger.info(f"Set Volume {round(self.volume * 100)}")  # NOQA

    async def callback_volume_down_button(self, ctx: discord.Interaction):
        if not await can_control_session(ctx, self):
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("You don't have permission to control this session.", ephemeral=True)
            return

        if self.voice_state and ctx.user.voice:
            adjustment = 0.1

            audio = self.audioObj
            self.volume = audio.volume
            audio.volume = max(0.0, self.volume - adjustment)
            self.volume = audio.volume

            # Update UI
            await self.update_callback_embed(ctx, update_buttons=False)
            logger.info(f"Set Volume {round(self.volume * 100)}")  # NOQA

    async def callback_forward_button(self, ctx: discord.Interaction):
        """30-second forward seek"""
        await self.shared_seek_callback(ctx, 30.0, is_forward=True)

    async def callback_rewind_button(self, ctx: discord.Interaction):
        """30-second rewind seek"""
        await self.shared_seek_callback(ctx, 30.0, is_forward=False)

    async def callback_forward_button_large(self, ctx: discord.Interaction):
        """5-minute forward seek"""
        await self.shared_seek_callback(ctx, 300.0, is_forward=True)

    async def callback_rewind_button_large(self, ctx: discord.Interaction):
        """5-minute rewind seek"""
        await self.shared_seek_callback(ctx, 300.0, is_forward=False)

    async def shared_seek(self, seek_amount, is_forward=True):
        """
        Move playback forward or backward with chapter boundary awareness.

        Parameters:
        - seek_amount: Number of seconds to seek (positive value)
        - is_forward: True for forward seeking, False for rewinding

        Returns audio object ready for playback.
        """
        # Stop session update
        self.session_update.stop()

        # Use our current tracked position as the baseline for seeking
        current_time = self.currentTime

        # Format timestamps for better readability in logs
        def format_time(seconds):
            minutes = int(seconds) // 60
            secs = int(seconds) % 60
            return f"{minutes}m {secs}s ({seconds:.2f}s)"

        if self.currentTime is None:
            raise RuntimeError("shared_seek called with currentTime=None")

        if self.currentChapter is None or self.chapterArray is None:
            # No chapter data, perform simple seek
            logger.warning("No chapter metadata, falling back to simple seek.")

            if is_forward:
                potential_time = self.currentTime + seek_amount
                if potential_time >= self.bookDuration:
                    if self.repeat_enabled:
                        logger.info("Seeked past book end (no chapters, repeat enabled) - restarting book")

                        # Handle restart directly
                        restart_success = await self.restart_media_from_beginning()
                        if restart_success:
                            # Send manual session sync
                            try:
                                updatedTime, duration, serverCurrentTime, finished_book = await c.bookshelf_session_update(
                                    item_id=self.bookItemID,
                                    session_id=self.sessionID,
                                    current_time=updateFrequency - 0.5,
                                    next_time=0.0)  # Explicitly sync to beginning

                                self.currentTime = updatedTime  # Should be 0.0
                                self.nextTime = None
                                logger.info(f"Manual sync after restart: {updatedTime}")
                            except Exception as e:
                                logger.error(f"Error syncing restart position: {e}")

                            # Restart the session update task
                            self._start_session_update()
                            return self.audioObj
                        else:
                            logger.error("Restart failed during seek")
                            await self.cleanup_session("restart failed")
                            return None

                    elif self.podcastAutoplay and self.isPodcast and not self.isLastEpisode:
                        # Handle podcast episode progression
                        logger.info("Seeked past episode end - moving to next episode")

                        if self.session_update.is_running():
                            self.session_update.stop()

                        # Mark current episode as finished
                        episode_id = getattr(self, 'episodeId', None)
                        try:
                            await c.bookshelf_mark_book_finished(self.bookItemID, self.sessionID, episode_id)
                            logger.info(f"Successfully marked episode {episode_id} as finished before progression")
                        except Exception as e:
                            logger.warning(f"Failed to mark episode as finished before progression: {e}")

                        # Move to next episode
                        success = await self.move_to_podcast_episode(relative_move=1)
                        if success:
                            self._start_session_update()
                            return self.audioObj
                        else:
                            logger.error("Failed to move to next episode")
                            await self.cleanup_session("episode progression failed")
                            return None

                    elif self.seriesAutoplay and self.currentSeries and not self.isLastBookInSeries:
                        logger.info("Seeked past book end (with chapters) - moving to next book in series")

                        if self.session_update.is_running():
                            self.session_update.stop()

                        success = await self.move_to_series_book("next")
                        if success:
                            self._start_session_update()
                            return self.audioObj
                        else:
                            logger.error("Failed to move to next book in series during seek")
                            await self.cleanup_session("series progression failed")
                            return None

                    else:
                        # Final fallback - mark as complete and cleanup
                        if self.isPodcast:
                            logger.info("Seeked past final episode - marking complete and cleaning up")
                        else:
                            logger.info("Seeked past book end - marking complete and cleaning up")

                        # Mark as finished while we still have session info
                        episode_id = getattr(self, 'episodeId', None) if self.isPodcast else None
                        try:
                            await c.bookshelf_mark_book_finished(self.bookItemID, self.sessionID, episode_id)
                            logger.info(
                                f"Successfully marked {'episode' if episode_id else 'book'} as finished via session sync")
                        except Exception as e:
                            logger.warning(f"Failed to mark as finished via session sync: {e}")

                        await self.cleanup_session("completed via seek past end")
                        return None

                self.nextTime = self.currentTime + seek_amount
            else:
                self.nextTime = max(0.0, self.currentTime - seek_amount)

        else:
            # Chapter data is available
            current_chapter = self.currentChapter
            current_index = next(
                (i for i, ch in enumerate(self.chapterArray) if ch.get('id') == current_chapter.get('id')), None)
            prev_chapter = self.chapterArray[
                current_index - 1] if current_index is not None and current_index > 0 else None
            next_chapter = self.chapterArray[current_index + 1] if current_index is not None and current_index < len(
                self.chapterArray) - 1 else None

            chapter_start = float(current_chapter.get("start", 0.0))
            time_from_chapter_start = self.currentTime - chapter_start

            if is_forward:
                if next_chapter and (chapter_start + seek_amount) > float(next_chapter.get("start", 0.0)):
                    self.nextTime = float(next_chapter.get("start", 0.0))
                    self.currentChapter = next_chapter
                    self.currentChapterTitle = next_chapter.get("title", "Unknown Chapter")
                    logger.debug("Forward: crossing into next chapter")
                else:
                    # Check if seeking would go past book end BEFORE setting nextTime
                    potential_time = self.currentTime + seek_amount
                    if potential_time >= self.bookDuration:
                        if self.repeat_enabled:
                            logger.info("Seeked past book end (with chapters, repeat enabled) - restarting book")

                            # Handle restart directly
                            restart_success = await self.restart_media_from_beginning()
                            if restart_success:
                                try:
                                    updatedTime, duration, serverCurrentTime, finished_book = await c.bookshelf_session_update(
                                        item_id=self.bookItemID,
                                        session_id=self.sessionID,
                                        current_time=updateFrequency - 0.5,
                                        next_time=0.0)

                                    self.currentTime = updatedTime
                                    self.nextTime = None
                                    logger.info(f"Manual sync after restart (no chapters): {updatedTime}")
                                except Exception as e:
                                    logger.error(f"Error syncing restart position: {e}")

                                # Restart the session update task
                                self._start_session_update()
                                return self.audioObj
                            else:
                                logger.error("Restart failed during seek")
                                await self.cleanup_session("restart failed")
                                return None

                        # Note no podcast logic here as they don't have chapters
                        elif self.seriesAutoplay and self.currentSeries and not self.isLastBookInSeries:
                            logger.info("Seeked past book end (with chapters) - moving to next book in series")

                            if self.session_update.is_running():
                                self.session_update.stop()

                            success = await self.move_to_series_book("next")
                            if success:
                                self._start_session_update()
                                return self.audioObj
                            else:
                                logger.error("Failed to move to next book in series during seek")
                                await self.cleanup_session("series progression failed")
                                return None

                        else:
                            logger.info(
                                "Seeked past book end (with chapters, no repeat) - marking complete and cleaning up")
                            await c.bookshelf_mark_book_finished(self.bookItemID, self.sessionID)
                            await self.cleanup_session("completed via seek past end")
                            return None

                    self.nextTime = min(self.bookDuration, self.currentTime + seek_amount)
                    logger.debug("Forward: simple time advance")
            else:
                # Backward seeking logic
                if time_from_chapter_start <= 5.0 and prev_chapter:
                    prev_start = float(prev_chapter.get("start", 0.0))
                    prev_end = chapter_start
                    back_time = seek_amount - time_from_chapter_start
                    self.nextTime = max(0.0, prev_end - back_time)
                    self.currentChapter = prev_chapter
                    self.currentChapterTitle = prev_chapter.get("title", "Unknown Chapter")
                    logger.debug("Rewind: jumping into previous chapter")
                elif time_from_chapter_start <= 30.0:
                    self.nextTime = max(0.0, chapter_start)
                    logger.debug("Rewind: returning to start of current chapter")
                else:
                    self.nextTime = max(0.0, self.currentTime - seek_amount)
                    logger.debug("Rewind: simple time rewind")

        # Update the current time to match where we're seeking
        self.currentTime = self.nextTime

        # Use unified session builder
        audio, actual_start_time, session_id, book_title, book_duration = await self.build_session(
            item_id=self.bookItemID,
            start_time=self.nextTime,
            episode_index=self.currentEpisodeIndex if self.isPodcast else 0,
            episodes=self.podcastEpisodes if self.isPodcast else None
        )

        # Send manual session sync
        await c.bookshelf_session_update(item_id=self.bookItemID, session_id=self.sessionID,
                                         current_time=updateFrequency - 0.5, next_time=self.nextTime)

        # Do an explicit check to make sure we have the latest chapter info
        # This is especially important after moving across chapter boundaries
        if not self.isPodcast:
            try:
                current_chapter, _, _, _ = await c.bookshelf_get_current_chapter(
                    item_id=self.bookItemID, current_time=self.currentTime)

                if current_chapter:
                    self.currentChapter = current_chapter
                    self.currentChapterTitle = current_chapter.get('title', 'Unknown Chapter')
                    logger.info(f"Final chapter verification: {self.currentChapterTitle}")
            except Exception as e:
                logger.error(f"Error in final chapter verification: {e}")

        self.audioObj = audio
        self.nextTime = None

        self._start_session_update()
        return audio

    # ----------------------------
    # Other non discord related functions
    # ----------------------------


async def setup(bot):
    await bot.add_cog(AudioPlayBack(bot))
