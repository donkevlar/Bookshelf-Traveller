import json
import json5
import logging
import os
from typing import Optional, List, Tuple
from functools import partial

import discord
from discord import app_commands
from discord.ext import commands
import bookshelfAPI as c
from ui_components import PaginationView
from utils import is_bot_owner
from settings import DEBUG_MODE, DEFAULT_PROVIDER, bookshelf_traveller_footer

logger = logging.getLogger("bot")

# SQLite Database Implementation
class SQLiteDatabase:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = None
        self.cursor = None

    async def connect(self):
        import aiosqlite
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self.conn = await aiosqlite.connect(self.db_path)
        self.cursor = await self.conn.cursor()
        logger.info(f"Connected to SQLite database: {self.db_path}")

    async def close(self):
        if self.conn:
            await self.conn.close()

    async def create_wishlist_table(self):
        await self.cursor.execute('''
CREATE TABLE IF NOT EXISTS wishlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    description TEXT NOT NULL,
    cover TEXT,
    provider TEXT NOT NULL,
    provider_id TEXT NOT NULL, 
    discord_id INTEGER NOT NULL,
    book_data TEXT NOT NULL,
    downloaded INTEGER NOT NULL DEFAULT 0,
    UNIQUE(title, author)
)
        ''')
        await self.conn.commit()

    async def insert_wishlist_data(self, title: str, author: str, description: str, cover: str,
                                   provider: str, provider_id: str, discord_id: int, data: str) -> bool:
        try:
            await self.cursor.execute('''
INSERT INTO wishlist (title, author, description, cover, provider, provider_id, discord_id, book_data) 
VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                                      (str(title), str(author), str(description), str(cover), str(provider),
                                       str(provider_id), int(discord_id), str(data)))
            await self.conn.commit()
            logger.info(f"Inserted: {title} by author {author}")
            return True
        except Exception as e:
            logger.warning(f"Failed to insert: {title}. Error: {e}")
            return False

    async def search_wishlist_db(self, discord_id: int = 0, title: str = "", provider_id: str = "") -> List[Tuple]:
        logger.debug('Searching for books in wishlist db!')

        if discord_id == 0 and title == "":
            await self.cursor.execute(
                '''SELECT title, author, description, cover, provider, provider_id, discord_id, book_data 
                   FROM wishlist WHERE downloaded = 0''')
        elif discord_id != 0 and title == "":
            logger.debug("Searching wishlist db using discord id!")
            await self.cursor.execute(
                '''SELECT title, author, description, cover, provider, provider_id, discord_id, book_data 
                   FROM wishlist WHERE discord_id = ? AND downloaded = 0''', (discord_id,))
        elif title != "" or provider_id != '':
            await self.cursor.execute(
                '''SELECT discord_id, book_data, title FROM wishlist 
                   WHERE (title LIKE ? OR provider_id = ?) AND downloaded = 0''',
                (f'%{title}%', provider_id))

        rows = await self.cursor.fetchall()
        return rows

    async def update_wishlist_db(self, discord_id: int, downloaded: int, title: str):
        await self.cursor.execute(
            '''UPDATE wishlist SET downloaded = ? WHERE title = ? AND discord_id = ?''',
            (downloaded, title, discord_id)
        )
        await self.conn.commit()

    async def search_all_wishlists(self) -> List[Tuple]:
        await self.cursor.execute('''
SELECT title, author, description, cover, provider, provider_id, discord_id, book_data, downloaded 
FROM wishlist''')
        rows = await self.cursor.fetchall()
        return rows


# Database Factory
def create_database() -> SQLiteDatabase:
    tasks_db_path = 'db/wishlist.db'
    return SQLiteDatabase(tasks_db_path)


# Global database instance
db: Optional[SQLiteDatabase] = None


async def initialize_database():
    global db
    db = create_database()
    await db.connect()
    await db.create_wishlist_table()
    logger.info("Initialized wishlist table using SQLite")


async def close_database():
    global db
    if db:
        await db.close()


# Wrapper functions for backward compatibility
async def insert_wishlist_data(title: str, author: str, description: str, cover: str, provider: str,
                               provider_id: str, discord_id: int, data: str) -> bool:
    return await db.insert_wishlist_data(title, author, description, cover, provider, provider_id, discord_id, data)


async def search_wishlist_db(discord_id: int = 0, title: str = "", provider_id: str = "") -> List[Tuple]:
    return await db.search_wishlist_db(discord_id, title, provider_id)


async def updated_wishlist_db(discord_id: int, downloaded: int, title: str):
    await db.update_wishlist_db(discord_id, downloaded, title)


async def search_all_wishlists() -> List[Tuple]:
    return await db.search_all_wishlists()


async def wishlist_search_embed(title: str, title_desc: str, author: str, cover: str, additional_info: str,
                                footer='', requested_by=''):
    embed_message = discord.Embed(title=title, description=title_desc)
    if requested_by != '':
        embed_message.add_field(name='Requested By:', value=requested_by)
    embed_message.add_field(name='Author', value=author)
    embed_message.add_field(name='Additional Information', value=additional_info, inline=False)
    embed_message.set_image(url=cover)
    embed_message.set_footer(text=bookshelf_traveller_footer + " | " + footer)

    return embed_message


async def mark_book_as_downloaded(title: str, discord_id: int) -> bool:
    logger.warning(f'Attempting to mark book {title} as downloaded from db!')
    try:
        await updated_wishlist_db(discord_id=discord_id, downloaded=1, title=title)
        logger.info(f"Successfully marked title {title} as downloaded in db!")
        return True
    except Exception as e:
        logger.error(f"Error while attempting to update {title}: {e}")
        return False


class WishlistRequestView(discord.ui.View):
    """One search, selection and request lifecycle belonging to one invoker."""

    def __init__(self, bot, author_id, books, provider, *, force=False, nudge=False):
        super().__init__(timeout=None)
        self.bot = bot
        self.author_id = author_id
        self.books = books
        self.provider = provider
        self.force = force
        self.nudge = nudge
        self.selected_book = None
        self.finished = False
        options = []
        for index, book in enumerate(books):
            description = f"Author: {book.get('author')} | Year: {book.get('publishedYear')}"
            options.append(discord.SelectOption(
                label=str(book['title'])[:100], value=str(index),
                description=description[:100]))
        self.selection = discord.ui.Select(
            options=options, placeholder="Select a book", custom_id="search_select_menu")
        self.selection.callback = self.on_search_menu_select
        self.add_item(self.selection)
        self.request = discord.ui.Button(
            style=discord.ButtonStyle.primary, label="Request",
            custom_id="request_button", disabled=True)
        self.request.callback = self.request_button_callback
        self.add_item(self.request)
        cancel = discord.ui.Button(
            style=discord.ButtonStyle.danger, label="Cancel", custom_id="cancel_button")
        cancel.callback = self.cancel_button_callback
        self.add_item(cancel)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This wishlist request is not for you", ephemeral=True)
            return False
        if self.finished:
            await interaction.response.send_message(
                "This wishlist request is already processing or complete.", ephemeral=True)
            return False
        return True

    async def on_search_menu_select(self, interaction):
        if not await self.interaction_check(interaction):
            return
        self.selected_book = self.books[int(self.selection.values[0])]
        book = self.selected_book
        embed = await wishlist_search_embed(
            title=book.get('title'), title_desc=book.get('subtitle'),
            author=book.get('author'), cover=book.get('cover'),
            additional_info=f"Narrator(s): {book.get('narrator')}\nPublished Year: {book.get('publishedYear')}\nLanguage: {book.get('language')}",
            footer=f"Search Provider: {self.provider}")
        self.request.disabled = False
        await interaction.response.edit_message(
            content=f"You selected: **{book.get('title')}**", embed=embed, view=self)

    async def request_button_callback(self, interaction):
        if not await self.interaction_check(interaction):
            return
        if self.selected_book is None:
            await interaction.response.send_message("Select a book first.", ephemeral=True)
            return
        # Claim this message before the first provider await; duplicate clicks cannot insert twice.
        self.finished = True
        await interaction.response.defer()
        book = self.selected_book
        title = book.get('title')
        try:
            if not self.force:
                found = await c.bookshelf_title_search(title)
                if any(title in item.get('title', '') for item in (found or [])):
                    await self.finish(interaction,
                        f"Title: {title} already exists in your library! use `force: True` option if you want to force it into your wishlist.",
                        False)
                    return
            provider_id = book.get('asin') if 'audible' in self.provider else book.get('id')
            result = await insert_wishlist_data(
                title=title, author=book.get('author'), description=book.get('description') or '',
                cover=book.get('cover'), provider=self.provider, provider_id=provider_id,
                discord_id=self.author_id, data=json.dumps(book))
            await self.finish(
                interaction,
                f"Successfully added title **{title}** to your wishlist!" if result else "Request already exists!",
                result)
            if result and self.nudge:
                application = self.bot.application
                if application is None:
                    application = await self.bot.application_info()
                embed = await wishlist_search_embed(
                    title=title, title_desc=book.get('subtitle') or '',
                    author=book.get('author'), cover=book.get('cover'),
                    additional_info=f"Narrator(s): {book.get('narrator')}\nPublished Year: {book.get('publishedYear')}\nLanguage: {book.get('language')}")
                await application.owner.send(
                    f"**{interaction.user}** has kindly requested **{title}**.", embed=embed)
        except Exception:
            logger.exception("Wishlist request failed")
            await interaction.followup.send(
                "Could not complete the request; check your wishlist before retrying.", ephemeral=True)

    async def finish(self, interaction, content, success):
        self.clear_items()
        self.add_item(discord.ui.Button(
            label="Success!" if success else "Failed!",
            style=discord.ButtonStyle.success if success else discord.ButtonStyle.danger,
            disabled=True))
        await interaction.edit_original_response(content=content, view=self)
        self.stop()

    async def cancel_button_callback(self, interaction):
        if not await self.interaction_check(interaction):
            return
        self.finished = True
        await interaction.response.defer()
        await interaction.delete_original_response()
        self.stop()


class WishList(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        await initialize_database()

    async def cog_unload(self):
        await close_database()

    async def wishlist_view_embed(self, author_id, search_all=False):
        result = await search_all_wishlists() if search_all else await search_wishlist_db(author_id)
        embeds = []
        for item in result:
            book = json5.loads(item[7])
            provider = DEFAULT_PROVIDER
            info = (f"Publisher: **{book.get('publisher')}**\n"
                    f"Year Published: **{book.get('publishedYear')}**\n"
                    f"Provided by: **{provider}**\nNarrator: **{book.get('narrator')}**\n")
            requested_by = ''
            if search_all:
                info = f"Downloaded: **{bool(item[8])}**\n" + info
                requested_by = (await self.bot.fetch_user(item[6])).name
            embeds.append(await wishlist_search_embed(
                title=book.get('title'), title_desc=book.get('subtitle'),
                author=book.get('author'), cover=book.get('cover'),
                additional_info=info, footer=f"Search Provider: {provider}",
                requested_by=requested_by))
        return embeds

    @app_commands.command(name="add-book", description="Add a book to your wishlist. Server wide command.")
    @app_commands.describe(title="Book Title", nudge="Let the bot owner know you REALLY want this one.",
                           provider="Search provider; type default for the configured provider.",
                           force="Skip library checks.")
    async def add_book_command(self, interaction: discord.Interaction, title: str,
                               nudge: bool, provider: str = DEFAULT_PROVIDER, force: bool = False):
        await interaction.response.defer(ephemeral=True)
        search = await c.bookshelf_search_books(title=title, provider=provider)
        books = []
        seen = set()
        for book in sorted(search, key=lambda item: item.get('publishedYear') or ''):
            name = book.get('title')
            if name is not None and name not in seen:
                seen.add(name)
                books.append(book)
                if len(books) == 25:
                    break
        if not books:
            await interaction.followup.send(f"No results found for title **{title}**", ephemeral=True)
            return
        view = WishlistRequestView(self.bot, interaction.user.id, books, provider,
                                   force=force, nudge=nudge)
        await interaction.followup.send(
            f"Search Result for Title **{title}**, provided by **{provider}**",
            view=view, ephemeral=True)

    @app_commands.command(name="remove-book", description="Manually remove a book from your wishlist.")
    @app_commands.describe(book="Your wishlist of books.")
    async def remove_book_command(self, interaction: discord.Interaction, book: str):
        await interaction.response.defer(ephemeral=True)
        result = await mark_book_as_downloaded(discord_id=interaction.user.id, title=book)
        await interaction.followup.send(
            f"Successfully removed {book} from your wishlist!" if result else
            f"Failed to remove {book} from your wishlist, please visit logs for additional details.",
            ephemeral=True)

    async def remove_wish_item_callback(self, interaction, displayed_embed, *, wishlist_user_id):
        if interaction.user.id != wishlist_user_id and not await is_bot_owner(interaction):
            await interaction.response.send_message("Permission Denied!", ephemeral=True)
            return
        result = await mark_book_as_downloaded(
            discord_id=wishlist_user_id, title=displayed_embed.title)
        await interaction.response.send_message(
            f"Successfully Removed Item **{displayed_embed.title}** from <@{wishlist_user_id}>'s wishlist! The list will be refreshed after the command is next used."
            if result else "Failed to remove the item; please check the logs.", ephemeral=True)

    @app_commands.command(name="wishlist", description="View your wishlist")
    @app_commands.describe(user="View a specific user's wishlist. Bot owner only.")
    async def view_wishlist(self, interaction: discord.Interaction, user: str = "0"):
        user_id = int(user)
        if user_id and not await is_bot_owner(interaction):
            await interaction.response.send_message("Permission Denied!", ephemeral=True)
            return
        wishlist_user_id = user_id or interaction.user.id
        await interaction.response.defer(ephemeral=True)
        embeds = await self.wishlist_view_embed(wishlist_user_id)
        if embeds:
            action = partial(self.remove_wish_item_callback, wishlist_user_id=wishlist_user_id)
            await PaginationView(
                embeds, interaction.user.id, action=action,
                action_emoji="🗑️", hide_on_close=True).send(interaction, ephemeral=True)
        else:
            await interaction.followup.send(
                "You currently don't have any items in your wishlist. Please use **`/add-book`** to add items to your wishlist.",
                ephemeral=True)

    @app_commands.command(name="view-all-wishlists", description="Bot owner command, view all wishlists.")
    @app_commands.check(is_bot_owner)
    async def view_all_wishlists(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        embeds = await self.wishlist_view_embed(interaction.user.id, search_all=True)
        if embeds:
            await PaginationView(embeds, interaction.user.id).send(interaction, ephemeral=True)
        else:
            await interaction.followup.send(
                "You currently don't have any items in your wishlist db. Please use **`/add-book`** to add items to your wishlist.",
                ephemeral=True)

    @remove_book_command.autocomplete("book")
    async def book_search_autocomplete(self, interaction: discord.Interaction, current: str):
        result = await search_wishlist_db(interaction.user.id)
        titles = [json5.loads(item[7]).get('title') for item in result]
        return [app_commands.Choice(name=title[:100], value=title)
                for title in titles if title and current.casefold() in title.casefold()][:25]

    @add_book_command.autocomplete("provider")
    async def add_book_provider_auto(self, interaction: discord.Interaction, current: str):
        providers = sorted(['google', 'openlibrary', 'itunes', 'audible', 'audible.ca',
                            'audible.uk', 'audible.au', 'audible.fr', 'audible.it',
                            'audible.in', 'audible.es', 'fantlab'])
        if current.lower() == 'default':
            return [app_commands.Choice(name=DEFAULT_PROVIDER, value=DEFAULT_PROVIDER)]
        return [app_commands.Choice(name=name, value=name)
                for name in providers if current.casefold() in name.casefold()][:25]

    @view_wishlist.autocomplete("user")
    async def user_wishlist_auto(self, interaction: discord.Interaction, current: str):
        if not await is_bot_owner(interaction):
            return []
        ids = dict.fromkeys(item[6] for item in await search_all_wishlists() if item[6])
        choices = []
        for user_id in ids:
            user = await self.bot.fetch_user(user_id)
            if current.casefold() in user.display_name.casefold():
                choices.append(app_commands.Choice(name=user.display_name[:100], value=str(user.id)))
            if len(choices) == 25:
                break
        return choices


async def setup(bot):
    await bot.add_cog(WishList(bot))
