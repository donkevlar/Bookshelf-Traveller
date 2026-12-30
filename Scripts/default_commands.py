import os
import logging
import traceback

import discord
from discord import app_commands, Embed
from discord.ext import commands
from ui_components import PaginationView, cover_files, page_covers
from datetime import datetime

# Local file imports
import bookshelfAPI as c
import settings
from utils import ownership_check, is_bot_owner, add_progress_indicators, get_extension_instance

# Logger Config
logger = logging.getLogger("bot")

# Global VARS
# Controls if ALL commands are ephemeral
EPHEMERAL_OUTPUT = settings.EPHEMERAL_OUTPUT


async def send_cover(ctx, item_id, embed, *, thumbnail=False, **kwargs):
    if not ctx.response.is_done():
        await ctx.response.defer(ephemeral=kwargs.get("ephemeral", False))
    try:
        files = await cover_files(item_id, embed, thumbnail=thumbnail)
    except Exception:
        logger.debug("Could not load artwork", exc_info=True)
        files = []
    try:
        return await ctx.followup.send(embed=embed, files=files, **kwargs)
    finally:
        for file in files:
            file.close()
            file.fp.close()


class PrimaryCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.ephemeral_output = settings.EPHEMERAL_OUTPUT

    # Slash Commands ----------------------------------------------------
    #

    # Pings the server
    @app_commands.check(is_bot_owner)
    @app_commands.command(name="ping", description="Latency of the discord bot server to the discord central shard. Default Command.")
    async def ping(self, ctx: discord.Interaction):
        latency = self.bot.latency
        if not latency or latency == float("inf"):
            message = "Latency data not available yet. Please try again in a few seconds."
        else:
            message = f'Discord BOT Server Latency: {round(latency * 1000)} ms'
        await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(message, ephemeral=True)
        logger.debug(f' Successfully sent command: ping')

    # Self-explanatory, pulls all a library's items
    @app_commands.command(name="all-library-items",
                   description=f"Get all library items from the currently signed in ABS user. Default Command.")
    @app_commands.describe(library_name="Select a library")
    async def all_library_items(self, ctx: discord.Interaction, library_name: str):
        try:
            await ctx.response.defer(ephemeral=self.ephemeral_output)
            library_items = await c.bookshelf_all_library_items(library_name)
            print(library_items)
            formatted_info = ""

            for items in library_items:
                print(items)
                title = items['title']
                author = items['author']
                # book_id = items['id']
                formatted_info += f"\nTitle: {title} | Author: {author}\n"

            pages = [Embed(description=formatted_info[index:index + 2000])
                     for index in range(0, len(formatted_info), 2000)] or [Embed(description="No library items found.")]
            paginator = PaginationView(pages, ctx.user.id, timeout=120)

            await paginator.send(ctx, ephemeral=self.ephemeral_output)

        except Exception as e:
            print(e)
            traceback.print_exc()
            logger.error(e)
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not complete this at the moment, please try again later.")

    # Retrieves a specific media item and it's progress
    @app_commands.command(name="media-progress",
                   description="Searches for the media item's progress. Default Command.")
    @app_commands.describe(book_title="Enter a book title")
    async def search_media_progress(self, ctx: discord.Interaction, book_title: str):
        try:
            await ctx.response.defer(ephemeral=self.ephemeral_output)
            img_url = os.getenv('OPT_IMAGE_URL')
            bookshelf_url = os.getenv('bookshelfURL')

            formatted_data = await c.bookshelf_item_progress(book_title) or {}

            chapter_progress, chapter_array, bookFinished, isPodcast = await c.bookshelf_get_current_chapter(
                book_title) or ({}, [], False, False)

            chapterTitle = "Book Finished" if bookFinished else chapter_progress.get('title', 'Unknown Chapter')

            title = formatted_data.get('title', 'Unknown Title')
            progress = formatted_data.get('progress', '0%')
            finished = formatted_data.get('finished', False)
            currentTime = formatted_data.get('currentTime', 0)
            totalDuration = formatted_data.get('totalDuration', 0)
            lastUpdated = formatted_data.get('lastUpdated', 'N/A')

            media_progress = (f"Progress: **{progress}**\nChapter Title: **{chapterTitle}**\n"
                              f"Time Progressed: **{currentTime}** Hours\n"
                              f"Total Duration: **{totalDuration}** Hours\n")
            media_status = f"Is Finished: **{finished}**\nLast Updated: **{lastUpdated}**\n"

            # Create Embed Message
            embed_message = Embed(
                title=f"{title}",
                description=f"Fun media progress stats :)",
                color=ctx.user.accent_color
            )
            embed_message.add_field(name="Media Progress", value=media_progress, inline=False)
            embed_message.add_field(name="Media Status", value=media_status, inline=False)

            # Ensure URL is set properly
            if img_url and "https" in img_url:
                bookshelf_url = img_url
            embed_message.url = f"{bookshelf_url}/item/{book_title}"

            # Send message
            await send_cover(ctx, book_title, embed_message, ephemeral=self.ephemeral_output)
            logger.info(f'Successfully sent command: media-progress')

        except Exception as e:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(
                "Could not complete this at the moment, likely due to no progress found. Please try again later",
                ephemeral=self.ephemeral_output)
            logger.warning(
                f'User:{self.bot.user} (ID: {self.bot.user.id}) | Error occurred: {e} | Command Name: media-progress')

    # Listening Stats, currently pulls the total time listened and converts it to hours
    @app_commands.command(name="listening-stats", description="Pulls the current ABS user's total listening time. Default Command")
    async def totalTime(self, ctx: discord.Interaction):
        try:
            formatted_sessions_string, data = await c.bookshelf_listening_stats()
            total_time = round(data.get('totalTime') / 60)  # Convert to Minutes
            if total_time >= 60:
                total_time = round(total_time / 60)  # Convert to hours
                message = f'Total Listening Time : {total_time} Hours'
            else:
                message = f'Total Listening Time : {total_time} Minutes'
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(message, ephemeral=self.ephemeral_output)
            logger.info(f' Successfully sent command: listening-stats')

        except Exception as e:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not get complete this at the moment, please try again later.")
            print("Error: ", e)
            logger.warning(
                f'User:{self.bot.user} (ID: {self.bot.user.id}) | Error occurred: {e} | Command Name: listening-stats')

    # Dynamic listening recap with customizable days or date range
    @app_commands.command(name="listening-recap",
                   description="Generate a listening recap summary for a specified timeframe. Default Command.")
    @app_commands.describe(days="Number of days to recap (default: 30, e.g. 7, 30, 90, 365)",
                           start_date="Start date (YYYY-MM-DD, optional)",
                           end_date="End date (YYYY-MM-DD, optional)")
    async def listening_recap(self, ctx: discord.Interaction, days: app_commands.Range[int, 1, 3650] = 30, start_date: str = None, end_date: str = None):
        try:
            await ctx.response.defer(ephemeral=self.ephemeral_output)

            now = datetime.now()
            start_ms = None
            end_ms = None

            if start_date:
                try:
                    dt_start = datetime.strptime(start_date.strip(), "%Y-%m-%d")
                    start_ms = int(dt_start.timestamp() * 1000)
                except Exception:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Invalid start_date format. Please use YYYY-MM-DD.", ephemeral=True)
                    return

            if end_date:
                try:
                    dt_end = datetime.strptime(end_date.strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999000)
                    end_ms = int(dt_end.timestamp() * 1000)
                except Exception:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Invalid end_date format. Please use YYYY-MM-DD.", ephemeral=True)
                    return

            if not start_ms:
                days_val = days if days and days > 0 else 30
                end_ms = end_ms or int(now.timestamp() * 1000)
                start_ms = end_ms - (days_val * 86400 * 1000)

            stats = await c.get_custom_listening_stats(start_time_ms=start_ms, end_time_ms=end_ms)

            timeframe_info = stats.get("timeframe", {})
            start_str = timeframe_info.get("startDate", start_date or "Start")
            end_str = timeframe_info.get("endDate", end_date or "Now")
            time_formatted = stats.get("timeFormatted", {}).get("display", "0m")

            embed_color = getattr(ctx.user, "accent_color", None) or 0x1ABC9C
            embed_message = Embed(
                title="📊 Listening Recap",
                description=f"Listening Summary ({start_str} to {end_str})",
                color=embed_color
            )

            embed_message.add_field(name="Total Listening Time", value=f"⏱️ **{time_formatted}**", inline=True)
            embed_message.add_field(name="Days Listened", value=f"📅 **{stats.get('daysListened', 0)}** days", inline=True)

            streak = stats.get("streak", 0)
            if streak > 0:
                embed_message.add_field(name="Streak", value=f"🔥 **{streak}** days", inline=True)

            top_day = stats.get("topDay", {})
            if top_day.get("date"):
                embed_message.add_field(name="Peak Day", value=f"🌟 {top_day['date']} ({top_day.get('formattedTime', '')})", inline=True)

            top_books = stats.get("topBooks", [])
            top_book_id = None
            if top_books:
                top_b = top_books[0]
                top_book_id = top_b.get("id")
                embed_message.add_field(
                    name="Top Audiobook",
                    value=f"🎧 **{top_b.get('title', 'Unknown Title')}**\nby *{top_b.get('author', 'Unknown Author')}* ({top_b.get('formattedTime', '')})",
                    inline=False
                )

            top_authors = stats.get("topAuthors", [])
            if top_authors:
                top_a = top_authors[0]
                embed_message.add_field(
                    name="Top Author",
                    value=f"✍️ **{top_a.get('name', 'Unknown Author')}** ({top_a.get('formattedTime', '')})",
                    inline=True
                )

            top_genres = stats.get("topGenres", [])
            if top_genres:
                top_g = top_genres[0]
                embed_message.add_field(
                    name="Top Genre",
                    value=f"🏷️ **{top_g.get('name', 'Unknown Genre')}** ({top_g.get('formattedTime', '')})",
                    inline=True
                )

            footer_text = getattr(settings, "bookshelf_traveller_footer", "Powered by Bookshelf Traveller 🕮")
            embed_message.set_footer(text=f"{footer_text} | Listening Recap")

            if top_book_id and top_book_id != "unknown":
                await send_cover(ctx, top_book_id, embed_message, thumbnail=True,
                                 ephemeral=self.ephemeral_output)
            else:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(embed=embed_message, ephemeral=self.ephemeral_output)
            logger.info("Successfully sent command: listening-recap")

        except Exception as e:
            logger.error(f"Error in listening_recap command: {e}")
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not generate listening recap at this time. Please try again later.", ephemeral=True)

    # Display a formatted list (embedded) of current libraries
    @app_commands.check(ownership_check)
    @app_commands.command(name="all-libraries",
                   description="Display all current libraries. Default Command")
    async def show_all_libraries(self, ctx: discord.Interaction):
        try:
            # Get Library Data from API
            library_data = await c.bookshelf_libraries()
            formatted_data = ""

            # Create Embed Message
            embed_message = Embed(
                title="All Libraries",
                description="This will display all of the current libraries in your audiobookshelf server.",
                color=ctx.user.accent_color
            )

            # Iterate over each key-value pair in the dictionary
            for name, (library_id, audiobooks_only) in library_data.items():
                formatted_data += f'\nName: {name} \nLibraryID: {library_id} \nAudiobooks Only: {audiobooks_only}\n\n'

            embed_message.add_field(name=f"Libraries", value=formatted_data, inline=False)

            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(embed=embed_message, ephemeral=self.ephemeral_output)
            logger.info(f' Successfully sent command: recent-sessions')

        except Exception as e:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not complete this at the moment, please try again later.")
            logger.warning(
                f'User:{self.bot.user} (ID: {self.bot.user.id}) | Error occured: {e} | Command Name: all-libraries')
            print("Error: ", e)

    # List the recent sessions, limited to 10 with API. Will merge if books are the same.
    @app_commands.check(ownership_check)
    @app_commands.command(name="recent-sessions",
                   description="Display up to 10 recent sessions from the current logged in ABS user. Default Command")
    async def show_recent_sessions(self, ctx: discord.Interaction):
        try:
            await ctx.response.defer(ephemeral=self.ephemeral_output)
            formatted_sessions_string, data = await c.bookshelf_listening_stats()

            img_url = os.getenv('OPT_IMAGE_URL')
            bookshelf_url = os.getenv('bookshelfURL')

            # Split formatted_sessions_string by newline character to separate individual sessions
            sessions_list = formatted_sessions_string.split('\n\n')
            count = 0
            embeds = []
            item_ids = []
            # Add each session as a separate field in the embed
            for session_info in sessions_list:
                count = count + 1
                # Split session info into lines
                session_lines = session_info.strip().split('\n')
                # Extract display title from the first line
                display_title = session_lines[0].split(': ')[1]
                author = session_lines[1].split(': ')[1]
                duration = session_lines[2].split(': ')[1]
                library_ID = session_lines[3].split(': ')[1]
                play_count = session_lines[4].split(': ')[1]
                aggregate_time = session_lines[5].split(': ')[1]

                # Create Embed Message
                embed_message = Embed(
                    title=f"Session {count} | {display_title}",
                    description=f"Recent Session Info",
                    color=ctx.user.accent_color
                )

                # Use display title as the name for the field
                embed_message.add_field(name='Author', value=author, inline=False)
                embed_message.add_field(name='Book Length', value=duration, inline=False)
                embed_message.add_field(name='Aggregate Session Time', value=aggregate_time, inline=False)
                embed_message.add_field(name='Number of Times a Session was Played', value=f'Play Count: {play_count}',
                                        inline=False)
                # embed_message.add_field(name='Library Item ID', value=library_ID, inline=False)
                # Set HTTPS URL if present
                if img_url and "https" in img_url:
                    bookshelf_url = img_url
                embed_message.url = f"{bookshelf_url}/item/{library_ID}"

                embeds.append(embed_message)
                item_ids.append(library_ID)

            paginator = PaginationView(embeds, ctx.user.id, timeout=120,
                                       files_for_page=page_covers(item_ids))
            await paginator.send(ctx, ephemeral=self.ephemeral_output)

            logger.info(f' Successfully sent command: recent-sessions')

        except Exception as e:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not complete this at the moment, please try again later.")
            logger.warning(
                f'User:{self.bot.user} (ID: {self.bot.user.id}) | Error occurred: {e} | Command Name: recent-sessions')
            print("Error: ", e)

    @app_commands.command(name="recently-added", description="Display the most recently added media items. Default Command.")
    @app_commands.describe(count="Number of items to display (1-20, default: 10)")
    async def recently_added(self, ctx: discord.Interaction, count: app_commands.Range[int, 1, 20] = 10):
        try:
            await ctx.response.defer(ephemeral=self.ephemeral_output)
        
            libraries = await c.bookshelf_libraries()
            all_items = []
        
            # Gather items from all libraries
            for name, (lib_id, audiobooks_only) in libraries.items():
                # Get items sorted by addedAt, most recent first
                items = await c.bookshelf_all_library_items(lib_id, params="sort=addedAt&desc=1&limit=20")
                all_items.extend(items)
        
            # Sort all items by addedTime and get the most recent ones
            items_sorted = sorted(all_items, key=lambda x: x.get('addedTime', 0), reverse=True)[:count]
        
            if not items_sorted:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No recently added items found.", ephemeral=self.ephemeral_output)
                return
        
            # Create embeds for each item
            embeds = []
            img_url = os.getenv('OPT_IMAGE_URL')
            bookshelf_url = os.getenv('bookshelfURL')
        
            for index, item in enumerate(items_sorted, 1):
                title = item.get('title', 'Unknown Title')
                author = item.get('author', 'Unknown Author')
                item_id = item.get('id')
                media_type = item.get('mediaType', 'book')
                added_time = item.get('addedTime', 0)
            
                # Convert timestamp to readable date
                if added_time:
                    date_added = datetime.fromtimestamp(added_time / 1000)
                    formatted_date = date_added.strftime('%Y-%m-%d %H:%M')
                else:
                    formatted_date = 'Unknown Date'
            
            
                # Create embed
                embed_message = Embed(
                    title=f"{index}. {title}",
                    description=f"Recently added to your library",
                    color=ctx.user.accent_color
                )
            
                embed_message.add_field(name="Author", value=author, inline=True)
                embed_message.add_field(name="Added", value=formatted_date, inline=True)
                embed_message.add_field(name="Media Type", value=media_type.title(), inline=True)
            
            
                # Set proper URL
                if img_url and "https" in img_url:
                    bookshelf_url = img_url
                embed_message.url = f"{bookshelf_url}/item/{item_id}"
            
                # Add footer
                embed_message.set_footer(text=f"{settings.bookshelf_traveller_footer} | Recently Added")
            
                embeds.append(embed_message)
        
            # Send embeds using paginator if multiple
            if len(embeds) > 1:
                paginator = PaginationView(embeds, ctx.user.id, timeout=120,
                                           files_for_page=page_covers([item.get('id') for item in items_sorted]))
                await paginator.send(ctx, ephemeral=self.ephemeral_output)
            else:
                await send_cover(ctx, items_sorted[0].get('id'), embeds[0], ephemeral=self.ephemeral_output)
            
            logger.info('Successfully sent command: recently-added')
        
        except Exception as e:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not complete this at the moment, please try again later.",
                          ephemeral=self.ephemeral_output)
            logger.warning(
                f'User:{ctx.user} (ID: {ctx.user.id}) | Error occurred: {e} | Command Name: recently-added')

    # Callback method for discover slash command
    async def callback_interaction_discover(self, interaction: discord.Interaction, current_embed: Embed):
        # The shared view supplies the page actually displayed to this user.
        itemID = current_embed.url.rsplit("/", 1)[-1]
        bookName = current_embed.title
        logger.info(f"Title: {bookName}, itemID: {itemID}")

        # Get the already loaded extension instead of recreating it
        playback = get_extension_instance(self.bot, "AudioPlayBack")
        # Attempt to play something
        if playback:
            await playback._play_audio_core(interaction, book=itemID) # NOQA
        else:
            logger.error("Failed to retrieve AudioPlayBack extension.")
            await (interaction.followup.send if interaction.response.is_done() else interaction.response.send_message)("Failed to play selected book, please try again later.")

    @app_commands.command(name="discover", description="Discover 10 random books from your library")
    @app_commands.describe(library="Select a specific library (optional)", genre="Filter by genre (optional)")
    async def discover_books(self, ctx: discord.Interaction, library: str = None, genre: str = None):
        try:
            await ctx.response.defer(ephemeral=self.ephemeral_output)
        
            # Get all books from specified library or all libraries
            all_books = []
            libraries = await c.bookshelf_libraries()



            if library:
                # Use specific library
                if library in [lib_id for name, (lib_id, audiobooks_only) in libraries.items()]:
                    books = await c.bookshelf_all_library_items(library)
                    all_books.extend(books)
                else:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Invalid library selected.", ephemeral=True)
                    return
            else:
                # Get books from all libraries
                for name, (lib_id, audiobooks_only) in libraries.items():
                    books = await c.bookshelf_all_library_items(lib_id)
                    all_books.extend(books)
        
            if not all_books:
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("No books found in your library.", ephemeral=True)
                return
        
            # Filter by genre if specified
            if genre:
                filtered_books = []
                for book in all_books:
                    try:
                        book_details = await c.bookshelf_get_item_details(book['id'])
                        book_genres = book_details.get('genres', '').lower()
                        if genre.lower() in book_genres:
                            filtered_books.append(book)
                    except:
                        continue
                all_books = filtered_books
            
                if not all_books:
                    await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"No books found with genre '{genre}'.", ephemeral=True)
                    return
        
            # Randomly select up to 10 books
            import random
            random_books = random.sample(all_books, min(10, len(all_books)))
        
            # Create embeds for each book
            embeds = []
            img_url = os.getenv('OPT_IMAGE_URL')
            bookshelf_url = os.getenv('bookshelfURL')
        
            for index, book in enumerate(random_books, 1):
                book_id = book.get('id')
                title = book.get('title', 'Unknown Title')
                author = book.get('author', 'Unknown Author')
            
                try:
                    # Get detailed book information
                    book_details = await c.bookshelf_get_item_details(book_id)
                    series = book_details.get('series', '')
                    narrator = book_details.get('narrator', '')
                    duration_seconds = book_details.get('duration', 0)
                    publisher = book_details.get('publisher', '')
                    published_year = book_details.get('publishedYear', '')
                    genres = book_details.get('genres', '')
                
                    # Format duration
                    if duration_seconds and duration_seconds > 0:
                        hours = duration_seconds // 3600
                        minutes = (duration_seconds % 3600) // 60
                        if hours > 0:
                            duration = f"{hours}h {minutes}m"
                        else:
                            duration = f"{minutes}m"
                    else:
                        duration = "Unknown"
                
                
                    # Create embed
                    embed_message = Embed(
                        title=f"🎲 Discovery #{index}: {title}",
                        description=series if series else f"by {author}",
                        color=0x3498db  # Blue color for discovery
                    )
                
                    # Add fields with available information
                    if series:
                        embed_message.add_field(name="Author", value=author, inline=True)
                
                    if narrator and narrator != 'Unknown Narrator':
                        embed_message.add_field(name="Narrator", value=narrator, inline=True)
                
                    if duration != "Unknown":
                        embed_message.add_field(name="Duration", value=duration, inline=True)
                
                    # Additional info
                    additional_info = []
                    if publisher and publisher != 'Unknown Publisher':
                        additional_info.append(f"**Publisher:** {publisher}")
                    if published_year and published_year != 'Unknown Year':
                        additional_info.append(f"**Year:** {published_year}")
                    if genres and genres != 'Unknown Genre':
                        additional_info.append(f"**Genres:** {genres}")
                
                    if additional_info:
                        embed_message.add_field(
                            name="Details", 
                            value="\n".join(additional_info), 
                            inline=False
                        )
                
                
                    # Set proper URL
                    if img_url and "https" in img_url:
                        bookshelf_url = img_url
                    embed_message.url = f"{bookshelf_url}/item/{book_id}"

                    # TODO Add a play button to the discover embed
                
                    # Add footer
                    embed_message.set_footer(text=f"{settings.bookshelf_traveller_footer} | Random Discovery")
                
                    embeds.append(embed_message)
                
                except Exception as e:
                    logger.error(f"Error getting details for book {book_id}: {e}")
                    # Create basic embed if detailed info fails
                    embed_message = Embed(
                        title=f"🎲 Discovery #{index}: {title}",
                        description=f"by {author}",
                        color=0x3498db
                    )
                    embed_message.url = f"{bookshelf_url}/item/{book_id}"
                    embeds.append(embed_message)
        
            # Send results
            if len(embeds) == 1:
                filter_text = f" from {library}" if library else ""
                genre_text = f" in genre '{genre}'" if genre else ""
                await send_cover(ctx, random_books[0].get('id'), embeds[0],
                    content=f"🎲 **Random Discovery**{filter_text}{genre_text}:",
                    ephemeral=self.ephemeral_output
                )
            else:
                paginator = PaginationView(embeds, ctx.user.id, timeout=300,
                                           files_for_page=page_covers([book.get('id') for book in random_books]),
                                           action=self.callback_interaction_discover, action_emoji="▶️")

                filter_text = f" from {library}" if library else ""
                genre_text = f" in genre '{genre}'" if genre else ""
            
                # Add intro message to paginator
                await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(
                    content=f"🎲 **{len(embeds)} Random Books Discovered**{filter_text}{genre_text}:",
                    ephemeral=self.ephemeral_output
                )
                await paginator.send(ctx, ephemeral=self.ephemeral_output)
        
            logger.info(f'Successfully sent command: discover ({len(embeds)} books)')
        
        except Exception as e:
            logger.error(f"Error in discover command: {e}")
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not discover books at this time. Please try again later.",
                          ephemeral=True)

    @discover_books.autocomplete("library")
    async def discover_library_autocomplete(self, ctx: discord.Interaction, current: str):
        try:
            library_data = await c.bookshelf_libraries()
            choices = []
        
            for name, (library_id, audiobooks_only) in library_data.items():
                if current.casefold() in name.casefold():
                    choices.append({"name": name, "value": library_id})
        
            return [app_commands.Choice(name=str(choice["name"])[:100], value=str(choice["value"]))
                    for choice in choices[:25]]
        except Exception as e:
            logger.error(f"Error in library autocomplete: {e}")
            return []

    @app_commands.command(name="search-book", description="Search for a book in your libraries. Default Command.")
    @app_commands.describe(book="Book Title")
    async def search_book(self, ctx: discord.Interaction, book: str):
        try:
            await ctx.response.defer(ephemeral=self.ephemeral_output)
            book_details = await c.bookshelf_get_item_details(book)

            title = book_details.get('title', 'Unknown Title')
            author = book_details.get('author', 'Unknown Author')
            series = book_details.get('series', '')
            narrators = book_details.get('narrator', 'Unknown Narrator')
            duration_seconds = book_details.get('duration', 0)
            publisher = book_details.get('publisher', 'Unknown Publisher')
            publishedYear = book_details.get('publishedYear', 'Unknown Year')
            genre = book_details.get('genres', 'Unknown Genre')
            language = book_details.get('language', 'Unknown Language')
            addedDate = book_details.get('addedDate', 0)

            # Handle addedDate conversion safely
            if addedDate and addedDate != 0:
                try:
                    if isinstance(addedDate, str):
                        # If it's already a string, try to parse it
                        converted_added_date = datetime.fromisoformat(addedDate.replace('Z', '+00:00'))
                        formatted_addedDate = converted_added_date.strftime('%Y-%m-%d')
                    else:
                        # If it's a timestamp
                        converted_added_date = datetime.utcfromtimestamp(addedDate / 1000)
                        formatted_addedDate = converted_added_date.strftime('%Y-%m-%d')
                except:
                    formatted_addedDate = 'Unknown Date'
            else:
                formatted_addedDate = 'Unknown Date'

            # Format duration safely
            if duration_seconds and duration_seconds > 0:
                if duration_seconds >= 3600:
                    duration = round(duration_seconds / 3600, 2)
                    duration = str(duration) + " Hours"
                elif duration_seconds >= 60:
                    duration = round(duration_seconds / 60, 2)
                    duration = str(duration) + " Minutes"
                else:
                    duration = str(duration_seconds) + " Seconds"
            else:
                duration = "Unknown Duration"

            embed_message = Embed(
                title=title,
                description=series if series else "Author: " + author,
                color=ctx.user.accent_color
            )

            # Only add series field if series exists and we have a description
            if series:
                embed_message.add_field(name='Author(s)', value=author or 'Unknown Author', inline=False)

            # Only add fields that have actual data
            if narrators and narrators != 'Unknown Narrator':
                embed_message.add_field(name='Narrator(s)', value=narrators, inline=False)

            # Build release info only with available data
            release_parts = []
            if publisher and publisher != 'Unknown Publisher':
                release_parts.append(f"Publisher: *{publisher}*")
            if publishedYear and publishedYear != 'Unknown Year':
                release_parts.append(f"Published Year: *{publishedYear}*")
            if formatted_addedDate != 'Unknown Date':
                release_parts.append(f"Added Date: *{formatted_addedDate}*")
        
            if release_parts:
                embed_message.add_field(name="Release Information", value="\n".join(release_parts), inline=False)

            # Build additional info only with available data
            add_parts = []
            if genre and genre != 'Unknown Genre':
                add_parts.append(f"Genres: *{genre}*")
            if duration != "Unknown Duration":
                add_parts.append(f"Duration: *{duration}*")
            if language and language != 'Unknown Language':
                add_parts.append(f"Language: *{language}*")

            if add_parts:
                embed_message.add_field(name="Additional Information", value="\n".join(add_parts), inline=False)
        
            await send_cover(ctx, book, embed_message, content=f"Book details for **{title}**", ephemeral=self.ephemeral_output)

        except Exception as e:
            logger.error(f"Error in search_book command: {e}")
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)("Could not retrieve book details. Please try again later.", ephemeral=True)

    @app_commands.check(ownership_check)
    @app_commands.command(name="setup-default-commands", description="Override optional command arguments. Note only affects default commands.")
    @app_commands.describe(ephemeral_output="force enable/disable ephemeral output for all default commands.")
    async def setup_default_commands(self, ctx: discord.Interaction, ephemeral_output: bool = None):
        if ephemeral_output is None:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"Ephemeral output currently set to **{self.ephemeral_output}**", ephemeral=True)
            return
        if ephemeral_output and not self.ephemeral_output:
            self.ephemeral_output = True
            success = True

        elif not ephemeral_output and self.ephemeral_output:
            self.ephemeral_output = False
            success = True

        else:
            success = False

        if success:
            result = f"Set ephemeral output to **{self.ephemeral_output}**"
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"Operation successful! {result}")
        else:
            await (ctx.followup.send if ctx.response.is_done() else ctx.response.send_message)(f"Operation failed, output was already set to {ephemeral_output}", ephemeral=True)

    # Autocomplete ----------------------------------------------------------------

    # Another Library Name autocomplete
    @all_library_items.autocomplete("library_name")
    async def autocomplete_all_library_items(self, ctx: discord.Interaction, current: str):
        library_data = await c.bookshelf_libraries()
        choices = []

        for name, (library_id, audiobooks_only) in library_data.items():
            if current.casefold() in name.casefold():
                choices.append({"name": name, "value": library_id})

        print(choices)
        return [app_commands.Choice(name=str(choice["name"])[:100], value=str(choice["value"]))
                    for choice in choices[:25]]

    # Autocomplete function, looks for the book title
    @search_media_progress.autocomplete("book_title")
    @search_book.autocomplete("book")
    async def search_media_auto_complete(self, ctx: discord.Interaction, current: str):
        user_input = current
        choices = []
        if user_input == "":
            try:
                formatted_sessions_string, data = await c.bookshelf_listening_stats()
                count = 0

                for sessions in data['recentSessions']:
                    bookID = sessions['bookId']
                    mediaMetadata = sessions['mediaMetadata']
                    title = sessions.get('displayTitle')
                    subtitle = mediaMetadata.get('subtitle')
                    display_author = sessions.get('displayAuthor')
                    itemID = sessions.get('libraryItemId')

                    name = f"{title} | {display_author}"

                    if len(name) <= 100:
                        pass
                    elif len(title) <= 100:
                        name = title
                    else:
                        logger.debug(f"Recent Session {count}: Title and Full name were longer than 100 characters, attempting subtitle.")
                        name = f"{subtitle} | {display_author}"

                        if len(name) <= 100:
                            pass
                        else:
                            logger.debug("Recent Session {count}: Subtitle was too long, falling back to recent session")
                            name = f"Recent Session {count}"

                    formatted_item = {"name": name, "value": itemID}

                    # Add episode_id field for podcasts
                    if sessions.get('mediaType') == 'podcast':
                        episode_id = sessions.get('episodeId')
                        if episode_id:
                            formatted_item["episode_id"] = episode_id

                    if formatted_item not in choices and bookID is not None:
                        count += 1
                        choices.append(formatted_item)

                # Add progress indicators
                choices, timed_out = await add_progress_indicators(choices)
                if timed_out:
                    logger.warning("Autocomplete progress check timed out for recent sessions")

                return [app_commands.Choice(name=str(choice["name"])[:100], value=str(choice["value"]))
                    for choice in choices[:25]]

            except Exception as e:
                logger.error(f"Error occured while loading autocomplete: {e}")
                return [app_commands.Choice(name=str(choice["name"])[:100], value=str(choice["value"]))
                    for choice in choices[:25]]

        else:
            try:
                titles_ = await c.bookshelf_title_search(user_input)

                for info in titles_:
                    logger.debug(f'Search results: {info}')
                    book_title = info["title"]
                    book_id = info["id"]
                    if len(book_title) <= 100:
                        choices.append({"name": f"{book_title}", "value": f"{book_id}"})
                    else:
                        logger.debug(f'title length is too long, attempting to use subtitle for id: {book_id}.')
                        book_details = await c.bookshelf_get_item_details(book_id)
                        subtitle = book_details.get('subtitle')
                        logger.debug(f"result for subtitle: {subtitle}")
                        if subtitle is not None:
                            logger.debug(f'Subtitle found: {subtitle} with length {len(subtitle)}.')
                            if len(subtitle) <= 100:
                                choices.append({"name": f"{subtitle}", "value": f"{book_id}"})

                # Add progress indicators
                choices, timed_out = await add_progress_indicators(choices)
                if timed_out:
                    logger.warning("Autocomplete progress check timed out for search results")

                return [app_commands.Choice(name=str(choice["name"])[:100], value=str(choice["value"]))
                    for choice in choices[:25]]

            except Exception as e:
                logger.error("Title autocomplete failed: %s", type(e).__name__)
                return [app_commands.Choice(name=str(choice["name"])[:100], value=str(choice["value"]))
                    for choice in choices[:25]]


async def setup(bot):
    await bot.add_cog(PrimaryCommands(bot))
