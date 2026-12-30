import asyncio
import io
import logging
import mimetypes
from pathlib import PurePosixPath
from urllib.parse import quote

from discord import ButtonStyle, Embed, File
from discord.ui import Button, Select, View


async def cover_files(item_id, embed, *, thumbnail=False, filename_prefix="cover"):
    """Bind authenticated image bytes to a fresh Discord upload, owned by caller."""
    import bookshelfAPI
    setter = embed.set_thumbnail if thumbnail else embed.set_image
    setter(url=None)
    cover = await bookshelfAPI.bookshelf_cover_bytes(item_id)
    if cover is None:
        return []
    content, content_type = cover
    filename = filename_prefix + (mimetypes.guess_extension(content_type) or '.img')
    setter(url=f"attachment://{filename}")
    return [File(io.BytesIO(content), filename=filename)]


async def cover_attachments(item_id, embed, existing=(), *, thumbnail=False, fetch_missing=True):
    """Retain a matching message cover, replacing only artwork this owner added.

    Message/interaction edits accept native Attachment and File objects together.
    New messages pass no existing attachments and receive only fresh Files.
    """
    existing = tuple(existing)
    role_prefix = "bookshelf-cover-thumbnail-" if thumbnail else "bookshelf-cover-image-"
    selected = role_prefix + quote(str(item_id), safe='')
    other = [attachment for attachment in existing
             if not attachment.filename.startswith(role_prefix)]
    matching = next((attachment for attachment in existing
                     if PurePosixPath(attachment.filename).stem == selected), None)
    if matching is not None:
        setter = embed.set_thumbnail if thumbnail else embed.set_image
        setter(url=f"attachment://{matching.filename}")
        return [*other, matching]
    if not fetch_missing:
        setter = embed.set_thumbnail if thumbnail else embed.set_image
        setter(url=None)
        return other
    files = await cover_files(item_id, embed, thumbnail=thumbnail, filename_prefix=selected)
    return [*other, *files]


def page_covers(item_ids, *, filename_prefix=None):
    import bookshelfAPI
    item_ids = tuple(item_ids)
    selected_token = bookshelfAPI.bookshelf_current_token() or ''

    async def files_for_page(index, page):
        try:
            options = {} if filename_prefix is None else {
                'filename_prefix': f'{filename_prefix}-{index}'}
            with bookshelfAPI.bookshelf_token_context(selected_token):
                return await cover_files(item_ids[index], page, **options)
        except Exception:
            page.set_image(url=None)
            logging.getLogger('bot').warning('Could not load page artwork', exc_info=True)
            return []
    return files_for_page


class PaginationView(View):
    """Native list UI; providers return fresh Files for each copied page.

    files_for_page(index, embed) may set attachment URLs on the copied embed.
    This view owns returned files through upload or discard. An action receives
    the displayed page, not a newer page whose artwork is still loading.
    """

    def __init__(self, pages, author_id, *, timeout=None, files_for_page=None,
                 action=None, action_emoji="✅", hide_on_close=False):
        if not pages:
            raise ValueError("Pagination requires at least one page")
        super().__init__(timeout=timeout)
        self.pages = list(pages)
        self.author_id = author_id
        self.files_for_page = files_for_page
        self.action = action
        self.hide_on_close = hide_on_close
        self.message = None
        self.index = 0
        self._displayed_page = None
        self._generation = 0
        self._closed = False
        self._edit_lock = asyncio.Lock()
        self._navigation = []
        for name, emoji, target in [
            ("first", "⏮️", lambda: 0),
            ("back", "⬅️", lambda: self.index - 1),
            ("next", "➡️", lambda: self.index + 1),
            ("last", "⏭️", lambda: len(self.pages) - 1),
        ]:
            if name == "next" and action is not None:
                button = Button(style=ButtonStyle.primary, emoji=action_emoji,
                                custom_id="pagination:action")
                button.callback = self._run_action
                self.add_item(button)
            button = Button(style=ButtonStyle.primary, emoji=emoji,
                            custom_id=f"pagination:{name}")

            async def navigate(interaction, selected=target):
                await self.show_page(interaction, selected())

            button.callback = navigate
            self._navigation.append((button, name))
            self.add_item(button)
        self._update_buttons()

    def _update_buttons(self):
        for button, name in self._navigation:
            button.disabled = self._closed or (
                self.index == 0 if name in ("first", "back")
                else self.index == len(self.pages) - 1)

    async def interaction_check(self, interaction):
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message("This paginator is not for you", ephemeral=True)
        return False

    async def send(self, interaction, *, ephemeral=False):
        if interaction.user.id != self.author_id:
            raise ValueError("The initial response must belong to the paginator user")
        if self.message is not None:
            raise RuntimeError("This paginator already has a message")
        await self._render(interaction, 0, initial=True, ephemeral=ephemeral)
        return self.message

    async def show_page(self, interaction, index):
        if not await self.interaction_check(interaction):
            return
        await self._render(interaction, index)

    async def _render(self, interaction, index, *, initial=False, ephemeral=False):
        if self._closed:
            return
        self.index = max(0, min(index, len(self.pages) - 1))
        selected = self.index
        self._generation += 1
        generation = self._generation
        page = self.pages[selected].copy()
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=ephemeral)
        files = await self.files_for_page(selected, page) if self.files_for_page else []
        try:
            async with self._edit_lock:
                if self._closed or generation != self._generation:
                    return
                self._update_buttons()
                if initial:
                    self.message = await interaction.followup.send(
                        embed=page, files=files, view=self, ephemeral=ephemeral, wait=True)
                else:
                    await self.message.edit(embed=page, attachments=files, view=self)
                self._displayed_page = page.copy()
        finally:
            for file in files:
                file.close()
                file.fp.close()

    async def _run_action(self, interaction):
        if self._closed or self._displayed_page is None or not await self.interaction_check(interaction):
            return
        page = self._displayed_page.copy()
        await self.action(interaction, page)

    def stop(self):
        self._closed = True
        self._generation += 1
        super().stop()

    async def close(self):
        self.stop()
        async with self._edit_lock:
            for button in self.children:
                button.disabled = True
            if self.message is not None:
                await self.message.edit(view=None if self.hide_on_close else self)

    async def on_timeout(self):
        await self.close()


# --- Playback Rows ---

def get_playback_view(play_state="playing", repeat_enabled=False, is_podcast=False,
                      has_chapters=True, is_series=False, is_first_book=False, is_last_book=False,
                      series_autoplay=True, is_first_episode=False, is_last_episode=False,
                      podcast_autoplay=True, episode_options=None, series_options=None):
    """Build dynamic playback control rows based on state"""
    is_paused = play_state == "paused"
    view = View(timeout=None)

    # Row 1: Volume and time controls
    view.add_item(Button(style=ButtonStyle.danger, label="-", custom_id='volume_down_button', row=0))
    view.add_item(Button(style=ButtonStyle.success, label="+", custom_id='volume_up_button', row=0))
    view.add_item(Button(style=ButtonStyle.secondary, label="-30s", custom_id='rewind_button', row=0))
    view.add_item(Button(style=ButtonStyle.secondary, label="+30s", custom_id='forward_button', row=0))

    # Row 2: Main playback controls
    view.add_item(Button(
            style=ButtonStyle.secondary if not is_paused else ButtonStyle.success,
            label="Resume" if is_paused else "Pause",
            custom_id='play_audio_button' if is_paused else 'pause_audio_button',
        row=1))
    view.add_item(Button(
            style=ButtonStyle.success if repeat_enabled else ButtonStyle.secondary,
            label="Repeat",
            custom_id='repeat_button',
        row=1))
    view.add_item(Button(style=ButtonStyle.danger, label="Stop", custom_id='stop_audio_button', row=1))

    # Row 3: Chapter Navigation
    if has_chapters:
        # Books with chapters get chapter navigation
        view.add_item(Button(style=ButtonStyle.primary, label="Prior Chapter", custom_id='previous_chapter_button', row=2))
        view.add_item(Button(style=ButtonStyle.primary, label="Next Chapter", custom_id='next_chapter_button', row=2))
    else:
        # Books without chapters and podcasts get large time jumps
        view.add_item(Button(style=ButtonStyle.primary, label="⠀⠀⠀-5m⠀⠀⠀", custom_id='rewind_button_large', row=2))
        view.add_item(Button(style=ButtonStyle.primary, label="⠀⠀⠀+5m⠀⠀⠀", custom_id='forward_button_large', row=2))

    # Row 4: Series/Episode Navigation
    if is_podcast:
        # Podcast episode navigation
        view.add_item(Button(
                disabled=is_first_episode,
                style=ButtonStyle.primary,
                label="← Newer",
                custom_id="previous_episode_button",
            row=3))
        view.add_item(Button(
                style=ButtonStyle.success if podcast_autoplay else ButtonStyle.secondary,
                label="Auto▶",
                custom_id="toggle_podcast_auto_button",
            row=3))
        view.add_item(Button(
                disabled=is_last_episode,
                style=ButtonStyle.primary,
                label="Older →",
                custom_id="next_episode_button",
            row=3))
    elif is_series:
        # Book series navigation
        view.add_item(Button(
                disabled=is_first_book,
                style=ButtonStyle.primary,
                label="Prior Book",
                custom_id="previous_book_button",
            row=3))
        view.add_item(Button(
                style=ButtonStyle.success if series_autoplay else ButtonStyle.secondary,
                label="Auto▶",
                custom_id="toggle_series_auto_button",
            row=3))
        view.add_item(Button(
                disabled=is_last_book,
                style=ButtonStyle.primary,
                label="Next Book",
                custom_id="next_book_button",
            row=3))

    # Row 5: Direct dropdown selection menus
    if is_podcast and episode_options:
        # Episode selection dropdown
        view.add_item(Select(
                options=episode_options,
                min_values=1,
                max_values=1,
                placeholder="Select Episode",
                custom_id='episode_select_menu',
            row=4))
    elif is_series and series_options:
        # Series book selection dropdown
        view.add_item(Select(
                options=series_options,
                min_values=1,
                max_values=1,
                placeholder="Select Book",
                custom_id='series_select_menu',
            row=4))

    return view


# --- Embeds ---

def create_playback_embed(book_title, chapter_title, progress, current_time, duration,
                          username, user_type, cover_image, color, volume, timestamp, version,
                          repeat_enabled=False, series_info=None, is_podcast=False):
    """Playback embed"""
    emoji = "🎙️" if is_podcast else "📖"

    embed = Embed(
        title=f"{emoji} {book_title}",
        description=f"Currently playing {book_title}",
        color=color
    )

    user_info = f"User: **{username}** (**{user_type}**)"
    embed.add_field(name='ABS Information', value=user_info)

    if is_podcast:
        playback_info = (
            f"Status: **Playing**\n"
            f"Progress: **{progress}**\n"
            f"Episode: **{chapter_title}**\n"
            f"Current Time: **{current_time}**\n"
            f"Episode Duration: **{duration}**\n"
            f"Current volume: **{round(volume * 100)}%**"
        )
    else:
        playback_info = (
            f"Status: **Playing**\n"
            f"Progress: **{progress}**\n"
            f"Current Chapter: **{chapter_title}**\n"
            f"Current Time: **{current_time}**\n"
            f"Book Duration: **{duration}**\n"
            f"Current volume: **{round(volume * 100)}%**"
        )

    if series_info:
        if is_podcast:
            # For podcasts, series_info contains episode position info
            series_text = f"**{series_info['name']}**"
        else:
            # For books, show series info normally
            series_text = f"Series: **{series_info['name']}** (Book {series_info['current']}/{series_info['total']})"
        playback_info += f"\n{series_text}"

    embed.add_field(name='Playback Information', value=playback_info)
    embed.set_image(url=cover_image)
    embed.set_footer(text=f"Powered by Bookshelf Traveller 🕮 | {version}\nDisplay Last Updated: {timestamp}")

    return embed


def create_book_info_embed(title, author, series, description, cover_url, color, additional_info=None):
    embed = Embed(title=title, description=description, color=color)
    embed.add_field(name="Author", value=author, inline=False)
    if series:
        embed.add_field(name="Series", value=series, inline=False)
    if additional_info:
        embed.add_field(name="Details", value=additional_info, inline=False)
    embed.set_image(url=cover_url)
    embed.set_footer(text="Powered by Bookshelf Traveller 🕮")
    return embed


# --- Common Buttons ---

def get_confirmation_buttons(confirm_id="confirm_button", cancel_id="cancel_button"):
    view = View(timeout=None)
    view.add_item(Button(style=ButtonStyle.success, label="Confirm", custom_id=confirm_id))
    view.add_item(Button(style=ButtonStyle.danger, label="Cancel", custom_id=cancel_id))
    return view


def get_wishlist_buttons(request_id="request_button", cancel_id="cancel_button"):
    view = View(timeout=None)
    view.add_item(Button(style=ButtonStyle.primary, label="Request", custom_id=request_id))
    view.add_item(Button(style=ButtonStyle.secondary, label="Cancel", custom_id=cancel_id))
    return view
