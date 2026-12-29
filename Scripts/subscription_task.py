import os
import time
import logging
import sys
import asyncio
import uuid
from typing import Optional, List, Tuple
from abc import ABC, abstractmethod

import bookshelfAPI as c
import settings as s
from multi_user import search_user_db
from wishlist import search_wishlist_db, mark_book_as_downloaded

import discord
from discord import Embed, app_commands
from discord.ext import commands, tasks
from ui_components import PaginationView, page_covers
from utils import is_bot_owner
from datetime import datetime, timedelta
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Logger configuration
logger = logging.getLogger("bot")

# Task configuration
TASK_FREQUENCY = 5  # Task execution interval in minutes

# Generate unique instance ID for distributed locking
INSTANCE_ID = str(uuid.uuid4())

# SQLite Implementation for Tasks
class SQLiteTaskDatabase:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = None
        self.cursor = None

    async def connect(self):
        import aiosqlite
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self.conn = await aiosqlite.connect(self.db_path)
        self.cursor = await self.conn.cursor()
        logger.info(f"Connected to SQLite task database: {self.db_path}")

    async def close(self):
        if self.conn:
            await self.conn.close()

    async def create_tasks_table(self):
        await self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                task TEXT NOT NULL,
                server_name TEXT NOT NULL,
                token TEXT,
                UNIQUE(channel_id, task)
            )
        ''')

        # Check if 'token' column exists
        await self.cursor.execute("PRAGMA table_info(tasks)")
        columns = [column[1] for column in await self.cursor.fetchall()]
        if 'token' not in columns:
            await self.cursor.execute("ALTER TABLE tasks ADD COLUMN token TEXT")

        await self.conn.commit()

    async def create_version_table(self):
        await self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS version_control (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                version TEXT,
                UNIQUE(version)
            )
        ''')
        await self.conn.commit()

    async def create_task_locks_table(self):
        """Create table for distributed task locking"""
        await self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS task_locks (
                task_name TEXT PRIMARY KEY,
                instance_id TEXT NOT NULL,
                locked_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
        ''')
        await self.conn.commit()

    async def create_message_tracking_table(self):
        """Create table to track sent messages and prevent duplicates"""
        await self.cursor.execute('''
            CREATE TABLE IF NOT EXISTS message_tracking (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER NOT NULL,
                book_id TEXT NOT NULL,
                message_type TEXT NOT NULL,
                sent_at INTEGER NOT NULL,
                UNIQUE(channel_id, book_id, message_type)
            )
        ''')
        # Create index for faster lookups
        await self.cursor.execute('''
            CREATE INDEX IF NOT EXISTS idx_message_tracking_lookup 
            ON message_tracking(channel_id, book_id, message_type)
        ''')
        await self.conn.commit()

    async def has_message_been_sent(self, channel_id: int, book_id: str, message_type: str) -> bool:
        """Check if a message has already been sent for this book in this channel"""
        # Clean up old tracking records (older than 7 days)
        seven_days_ago = int((datetime.now() - timedelta(days=7)).timestamp())
        await self.cursor.execute('DELETE FROM message_tracking WHERE sent_at < ?', (seven_days_ago,))
        await self.conn.commit()

        # Check if message exists
        await self.cursor.execute('''
            SELECT 1 FROM message_tracking 
            WHERE channel_id = ? AND book_id = ? AND message_type = ?
        ''', (channel_id, book_id, message_type))
        result = await self.cursor.fetchone()
        return result is not None

    async def mark_message_as_sent(self, channel_id: int, book_id: str, message_type: str):
        """Mark a message as sent to prevent duplicates"""
        now = int(datetime.now().timestamp())
        try:
            await self.cursor.execute('''
                INSERT INTO message_tracking (channel_id, book_id, message_type, sent_at)
                VALUES (?, ?, ?, ?)
            ''', (channel_id, book_id, message_type, now))
            await self.conn.commit()
        except Exception as e:
            # Already exists, that's fine
            logger.debug(f"Message already tracked: {e}")

    async def acquire_lock(self, task_name: str, lock_duration_seconds: int = 30) -> bool:
        """Attempt to acquire a lock for a task"""
        now = int(datetime.now().timestamp())
        expires_at = now + lock_duration_seconds

        try:
            # Clean up expired locks first
            await self.cursor.execute(
                'DELETE FROM task_locks WHERE expires_at < ?', (now,)
            )
            await self.conn.commit()

            # Try to insert lock
            await self.cursor.execute(
                '''INSERT INTO task_locks (task_name, instance_id, locked_at, expires_at)
                   VALUES (?, ?, ?, ?)''',
                (task_name, INSTANCE_ID, now, expires_at)
            )
            await self.conn.commit()
            return True
        except Exception as e:
            # Lock already exists or other error
            logger.debug(f"Could not acquire lock for {task_name}: {e}")
            return False

    async def release_lock(self, task_name: str):
        """Release a lock held by this instance"""
        await self.cursor.execute(
            'DELETE FROM task_locks WHERE task_name = ? AND instance_id = ?',
            (task_name, INSTANCE_ID)
        )
        await self.conn.commit()

    async def check_lock_owner(self, task_name: str) -> bool:
        """Check if this instance owns the lock"""
        now = int(datetime.now().timestamp())
        await self.cursor.execute(
            '''SELECT instance_id FROM task_locks 
               WHERE task_name = ? AND expires_at > ?''',
            (task_name, now)
        )
        result = await self.cursor.fetchone()
        return result and result[0] == INSTANCE_ID

    async def insert_data(self, discord_id: int, channel_id: int, task: str, server_name: str, token: str) -> bool:
        try:
            await self.cursor.execute('''
                INSERT INTO tasks (discord_id, channel_id, task, server_name, token) VALUES (?, ?, ?, ?, ?)''',
                                      (int(discord_id), int(channel_id), task, server_name, token))
            await self.conn.commit()
            logger.info(f"Inserted: {discord_id} into tasks table!")
            return True
        except Exception as e:
            logger.warning(f"Failed to insert: {discord_id} with task {task}. Error: {e}")
            return False

    async def insert_version(self, version: str) -> bool:
        try:
            await self.cursor.execute('''INSERT INTO version_control (version) VALUES (?)''', (version,))
            await self.conn.commit()
            return True
        except Exception as e:
            logger.warning(f"Failed to insert version: {version}. Error: {e}")
            return False

    async def search_version_db(self) -> List[Tuple]:
        await self.cursor.execute('''SELECT id, version FROM version_control''')
        rows = await self.cursor.fetchall()
        return rows

    async def remove_task_db(self, task: str = '', discord_id: int = 0, db_id: int = 0) -> bool:
        logger.warning(f'Attempting to delete task {task} with discord id {discord_id} from db!')
        try:
            if task != '' and discord_id != 0:
                await self.cursor.execute("DELETE FROM tasks WHERE task = ? AND discord_id = ?",
                                          (task, int(discord_id)))
                await self.conn.commit()
                logger.info(f"Successfully deleted task {task} with discord id {discord_id} from db!")
                return True
            elif db_id != 0:
                await self.cursor.execute("DELETE FROM tasks WHERE id = ?", (int(db_id),))
                await self.conn.commit()
                logger.info(f"Successfully deleted task with id {db_id}")
                return True
        except Exception as e:
            logger.error(f"Error while attempting to delete {task}: {e}")
            return False

    async def search_task_db(self, discord_id: int = 0, task: str = '', channel_id: int = 0,
                             override_response: str = '') -> Optional[List[Tuple]]:
        override = False

        if override_response != '':
            response = override_response
            logger.warning(response)
            override = True
        else:
            logger.info('Initializing sqlite db search for subscription task module.')

        if channel_id != 0 and task == '' and discord_id == 0:
            option = 1
            if not override:
                logger.info(f'OPTION {option}: Searching db using channel ID in tasks table.')
            await self.cursor.execute('''
                SELECT discord_id, task FROM tasks WHERE channel_id = ?
            ''', (channel_id,))
            rows = await self.cursor.fetchall()

        elif discord_id != 0 and task != '' and channel_id == 0:
            option = 2
            if not override:
                logger.info(f'OPTION {option}: Searching db using discord ID and task name in tasks table.')
            await self.cursor.execute('''
                SELECT channel_id, server_name FROM tasks WHERE discord_id = ? AND task = ?
            ''', (discord_id, task))
            row = await self.cursor.fetchone()
            rows = [row] if row else []

        elif discord_id != 0 and task == '' and channel_id == 0:
            option = 3
            if not override:
                logger.info(f'OPTION {option}: Searching db using discord ID in tasks table.')
            await self.cursor.execute('''
                SELECT task, channel_id, id, token FROM tasks WHERE discord_id = ?
            ''', (discord_id,))
            rows = await self.cursor.fetchall()

        elif task != '':
            option = 4
            if not override:
                logger.info(f'OPTION {option}: Searching db using task name in tasks table.')
            await self.cursor.execute('''
                SELECT task, channel_id, id, token, server_name FROM tasks WHERE task = ?
            ''', (task,))
            rows = await self.cursor.fetchall()

        else:
            option = 5
            if not override:
                logger.info(f'OPTION {option}: Searching db using no arguments in tasks table.')
            await self.cursor.execute('''SELECT discord_id, task, channel_id, server_name FROM tasks''')
            rows = await self.cursor.fetchall()

        if rows:
            if not override:
                logger.info(
                    f'Successfully found query using option: {option} using table tasks in subscription task module.')
        else:
            if not override:
                logger.warning('Query returned null using table tasks, an error may follow.')

        return rows

    async def get_server_name(self, discord_id: int = 0, task: str = '') -> str:
        """Retrieve server nickname from tasks table."""
        default_name = os.getenv("DEFAULT_SERVER_NAME", "Audiobookshelf")
        try:
            if discord_id != 0 and task != '':
                await self.cursor.execute(
                    "SELECT server_name FROM tasks WHERE discord_id = ? AND task = ? LIMIT 1",
                    (int(discord_id), task)
                )
            elif discord_id != 0:
                await self.cursor.execute(
                    "SELECT server_name FROM tasks WHERE discord_id = ? LIMIT 1",
                    (int(discord_id),)
                )
            elif task != '':
                await self.cursor.execute(
                    "SELECT server_name FROM tasks WHERE task = ? LIMIT 1",
                    (task,)
                )
            else:
                await self.cursor.execute(
                    "SELECT server_name FROM tasks LIMIT 1"
                )
            row = await self.cursor.fetchone()
            if row and row[0]:
                return row[0]
        except Exception as e:
            logger.error(f"Error retrieving server name from tasks: {e}")
        return default_name


# Database Factory for Tasks
def create_task_database() -> SQLiteTaskDatabase:
    db_path = 'db/tasks.db'
    return SQLiteTaskDatabase(db_path)


# Global database instance
task_db: Optional[SQLiteTaskDatabase] = None


async def initialize_task_database():
    global task_db
    task_db = create_task_database()
    await task_db.connect()
    await task_db.create_tasks_table()
    await task_db.create_version_table()
    await task_db.create_task_locks_table()
    await task_db.create_message_tracking_table()
    logger.info("Initialized tasks database using SQLite")
    logger.info(f"Instance ID: {INSTANCE_ID}")


async def close_task_database():
    global task_db
    if task_db:
        await task_db.close()
        task_db = None


# Wrapper functions for backward compatibility
async def insert_data(discord_id: int, channel_id: int, task: str, server_name: str, token: str) -> bool:
    return await task_db.insert_data(discord_id, channel_id, task, server_name, token)


async def insert_version(version: str) -> bool:
    return await task_db.insert_version(version)


async def search_version_db() -> List[Tuple]:
    return await task_db.search_version_db()


async def remove_task_db(task: str = '', discord_id: int = 0, db_id: int = 0) -> bool:
    return await task_db.remove_task_db(task, discord_id, db_id)


async def search_task_db(discord_id: int = 0, task: str = '', channel_id: int = 0,
                         override_response: str = '') -> Optional[List[Tuple]]:
    return await task_db.search_task_db(discord_id, task, channel_id, override_response)


async def get_server_name_db(discord_id: int = 0, task: str = "new-book-check") -> str:
    """Retrieve server nickname from database."""
    if task_db:
        return await task_db.get_server_name(discord_id, task)
    return os.getenv("DEFAULT_SERVER_NAME", "Audiobookshelf")


async def acquire_task_lock(task_name: str, lock_duration_seconds: int = 30) -> bool:
    """Acquire a distributed lock for a task"""
    return await task_db.acquire_lock(task_name, lock_duration_seconds)


async def release_task_lock(task_name: str):
    """Release a distributed lock for a task"""
    await task_db.release_lock(task_name)


async def check_task_lock_owner(task_name: str) -> bool:
    """Check if this instance owns the task lock"""
    return await task_db.check_lock_owner(task_name)


async def has_message_been_sent(channel_id: int, book_id: str, message_type: str) -> bool:
    """Check if a message has already been sent"""
    return await task_db.has_message_been_sent(channel_id, book_id, message_type)


async def mark_message_as_sent(channel_id: int, book_id: str, message_type: str):
    """Mark a message as sent"""
    await task_db.mark_message_as_sent(channel_id, book_id, message_type)


async def conn_test():
    """
    Test Audiobookshelf connection and verify user permissions.

    Returns:
        bool: True if user is admin/root, False otherwise
    """
    auth_test, user_type, user_locked = await c.bookshelf_auth_test()
    logger.info(f"Logging user in and verifying role.")

    # Exit if user account is locked
    if user_locked:
        logger.warning("User locked from logging in, please unlock via web GUI.")
        sys.exit("User locked from logging in, please unlock via web GUI.")

    # Verify admin privileges
    ADMIN_USER = False
    if user_type == "root" or user_type == "admin":
        ADMIN_USER = True
        logger.info(f"ABS user logged in as ADMIN with type: {user_type}")
    else:
        logger.info(f"ABS user logged in as NON-ADMIN with type: {user_type}")
    return ADMIN_USER


async def newBookList(task_frequency=TASK_FREQUENCY) -> list:
    """
    Retrieve books added within the specified time period.

    Args:
        task_frequency: Lookback period in minutes (default: TASK_FREQUENCY)

    Returns:
        list: Books added within the time period with metadata
    """
    logger.debug("Initializing NewBookList function")
    items_added = []
    current_time = datetime.now()

    try:
        libraries = await c.bookshelf_libraries() or {}
        library_count = len(libraries)
        logger.debug(f'Found {library_count} libraries')

        time_minus_delta = current_time - timedelta(minutes=task_frequency)
        timestamp_minus_delta = int(time.mktime(time_minus_delta.timetuple()) * 1000)

        for name, (library_id, audiobooks_only) in libraries.items():
            library_items = await c.bookshelf_all_library_items(library_id, params="sort=addedAt&desc=1") or []

            for item in library_items:
                latest_item_time_added = int(item.get('addedTime') or 0)
                latest_item_title = item.get('title') or 'Unknown Title'
                latest_item_type = item.get('mediaType')
                latest_item_author = item.get('author') or 'Unknown Author'
                latest_item_bookID = item.get('id')
                try:
                    latest_item_provider_id = item.get('asin', '')
                except Exception as e:
                    latest_item_provider_id = ''
                    logger.debug("Couldn't fetch asin from item. Likely was not set with metadata.")
                    logger.debug(f"Error: {e}")

                if "(Abridged)" in latest_item_title:
                    latest_item_title = latest_item_title.replace("(Abridged)", '').strip()
                if "(Unabridged)" in latest_item_title:
                    latest_item_title = latest_item_title.replace("(Unabridged)", '').strip()

                formatted_time = latest_item_time_added / 1000
                formatted_time = datetime.fromtimestamp(formatted_time)
                formatted_time = formatted_time.strftime('%Y/%m/%d %H:%M')

                if latest_item_time_added >= timestamp_minus_delta and latest_item_type == 'book':
                    items_added.append({"title": latest_item_title, "addedTime": formatted_time,
                                        "author": latest_item_author, "id": latest_item_bookID,
                                        "provider_id": latest_item_provider_id})

    except Exception as e:
        logger.error(f"Error in newBookList: {e}", exc_info=True)

    return items_added


class SubscriptionTask(commands.Cog):
    def __init__(self, bot):
        """Initialize the subscription task extension."""
        self.bot = bot
        self._startup_task = None
        self.TaskChannel = None
        self.TaskChannelID = None
        self.ServerNickName = ''
        self.embedColor = None
        self.bot.admin_token = None

    async def cog_load(self):
        await initialize_task_database()
        self._startup_task = asyncio.create_task(self.tasks_startup())

    async def cog_unload(self):
        pending = [self._startup_task]
        for loop in (self.newBookTask, self.finishedBookTask):
            pending.append(loop.get_task())
            loop.cancel()
        for task in pending:
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in pending if task is not None),
                             return_exceptions=True)
        await close_task_database()

    async def get_server_name_db(self, discord_id: int = 0, task: str = "new-book-check") -> str:
        server_name = os.getenv("DEFAULT_SERVER_NAME", "Audiobookshelf")

        try:
            if task_db:
                server_name = await task_db.get_server_name(discord_id=discord_id, task=task)
        except Exception as e:
            logger.error(f"Error retrieving server name: {e}")

        logger.debug(f"Setting server nickname to {server_name}")
        self.ServerNickName = server_name
        return server_name

    async def send_book_notification(self, destination, content, embeds, item_ids, *, edit=False):
        if len(embeds) != len(item_ids):
            raise ValueError('Notification pages and item IDs must match')
        pages = [embed.copy() for embed in embeds]
        artwork = page_covers(item_ids, filename_prefix='book-cover')
        files = []
        try:
            for index, page in enumerate(pages):
                files.extend(await artwork(index, page))
            if edit:
                message = await destination.send(content=content)
                return await message.edit(embeds=pages, attachments=files)
            return await destination.send(content=content, embeds=pages, files=files)
        finally:
            for file in files:
                file.close()
                file.fp.close()

    async def send_user_wishlist(self, discord_id: int, title: str, author: str, embed: list, item_id: str):
        """
        Send wishlist notification to user when their requested book becomes available.

        Args:
            discord_id: Discord user ID to notify
            title: Book title
            author: Book author
            embed: Discord embed message
        """
        user = await self.bot.fetch_user(discord_id)
        result = await search_task_db(discord_id=discord_id, task='new-book-check')
        name = ''

        if result:
            try:
                name = result[1]
            except (TypeError, IndexError) as error:
                logger.error(f"Couldn't assign server name, {error}")
                name = "Audiobookshelf"

        # Compose wishlist notification message
        msg = f"Hello **{user.display_name}**, one of your wishlisted books has become available! **{title}** by author **{author}** is now available on your Audiobookshelf server: **{name}**!"
        if len(embed) > 10:
            for emb in embed:
                await self.send_book_notification(user, msg, [emb], [item_id])
        else:
            await self.send_book_notification(user, msg, embed, [item_id] * len(embed))

    async def NewBookCheckEmbed(self, task_frequency=TASK_FREQUENCY, enable_notifications=False, items_added=None):
        """
        Create embed messages for newly added books.

        Args:
            task_frequency: Lookback period in minutes
            enable_notifications: Whether to send wishlist notifications
            items_added: Optional pre-fetched list of newly added books

        Returns:
            list: Discord embed messages for new books
        """
        bookshelfURL = os.getenv("bookshelfURL", "http://127.0.0.1")
        img_url = os.getenv('OPT_IMAGE_URL')

        if not self.ServerNickName:
            self.ServerNickName = "Audiobookshelf"

        if items_added is None:
            items_added = await newBookList(task_frequency) or []

        if items_added:
            count = 0
            total_item_count = len(items_added)
            embeds = []
            wishlist_titles = []
            logger.info(f'{total_item_count} New books found, executing Task!')

            for item in items_added:
                count += 1
                title = item.get('title', 'Unknown Title')
                author = item.get('author', 'Unknown Author')
                addedTime = item.get('addedTime', 'Unknown Time')
                bookID = item.get('id', 'Unknown ID')

                logger.debug(f"Processing book: {title}")

                wishlisted = False

                wl_search = await search_wishlist_db(title=title)
                if wl_search:
                    wishlisted = True
                    wishlist_titles.append(title)

                embed_message = Embed(
                    title=f"{title}",
                    description=f"Recently added book for [{self.ServerNickName}]({bookshelfURL})",
                    color=self.embedColor or 0xe67e22
                )

                embed_message.add_field(name="Title", value=title, inline=False)
                embed_message.add_field(name="Author", value=author)
                embed_message.add_field(name="Added Time", value=addedTime)
                embed_message.add_field(name="Additional Information", value=f"Wishlisted: **{wishlisted}**",
                                        inline=False)

                # Ensure URL is properly assigned
                item_url = img_url if (img_url and "https" in img_url) else bookshelfURL
                embed_message.url = f"{item_url}/item/{bookID}"

                embed_message.set_footer(text=f"{s.bookshelf_traveller_footer} | {self.ServerNickName}")

                embeds.append(embed_message)

                if wl_search:
                    for user in wl_search:
                        discord_id = user[0]
                        search_title = user[2]
                        if enable_notifications:
                            # Send notification and update database
                            await self.send_user_wishlist(discord_id=discord_id, title=title, author=author,
                                                          embed=[embed_message], item_id=bookID)
                            await mark_book_as_downloaded(discord_id=discord_id, title=search_title)

            return embeds
        return []

    @staticmethod
    async def getFinishedBooks():
        """
        Retrieve books that users have finished within the task frequency period.

        Returns:
            list: Finished books with user and completion information
        """
        current_time = datetime.now()
        book_list = []
        try:
            books = await c.bookshelf_get_valid_books()
            users = await c.get_users()

            time_minus_delta = current_time - timedelta(minutes=TASK_FREQUENCY)
            timestamp_minus_delta = int(time.mktime(time_minus_delta.timetuple()) * 1000)

            count = 0
            if users and books:

                for user in users['users']:
                    user_id = user.get('id')
                    username = user.get('username')

                    endpoint = f'/users/{user_id}'
                    r = await c.bookshelf_conn(endpoint=endpoint, GET=True)
                    if r.status_code == 200:
                        user_data = r.json()

                        for media in user_data['mediaProgress']:

                            media_type = media['mediaItemType']
                            libraryItemId = media['libraryItemId']
                            displayTitle = media.get('displayTitle')
                            finished = bool(media.get('isFinished'))

                            # Only process finished books (not podcasts)
                            if media_type == 'book' and finished:

                                finishedAtTime = int(media.get('finishedAt'))

                                # Format timestamp for display
                                formatted_time = finishedAtTime / 1000
                                formatted_time = datetime.fromtimestamp(formatted_time)
                                formatted_time = formatted_time.strftime('%Y/%m/%d %H:%M')

                                if finishedAtTime >= timestamp_minus_delta:
                                    count += 1
                                    media['username'] = username
                                    book_list.append(media)
                                    logger.info(
                                        f'User {username}, finished Book: {displayTitle} with  ID: {libraryItemId} at {formatted_time}')

                logger.info(f"Total Found Books: {count}")

        except Exception as e:
            logger.error(f"Error occurred while attempting to get finished book: {e}")

        return book_list

    async def FinishedBookEmbeds(self, book_list: list):
        """
        Create embed messages for finished books.

        Args:
            book_list: List of finished books with metadata

        Returns:
            list: Discord embed messages for finished books
        """
        count = 0
        embeds = []
        serverURL = os.getenv("bookshelfURL", "http://127.0.0.1")
        img_url = os.getenv('OPT_IMAGE_URL')
        for book in book_list:
            count += 1
            title = book.get('displayTitle', 'No Title Provided')
            bookID = book.get('libraryItemId')
            finishedAtTime = int(book.get('finishedAt'))
            username = book.get('username')

            # Convert time to regular format
            formatted_time = finishedAtTime / 1000
            formatted_time = datetime.fromtimestamp(formatted_time)
            formatted_time = formatted_time.strftime('%Y/%m/%d %H:%M')

            # Construct embed message
            embed_message = Embed(
                title=f"{count}. Recently Finished Book | {title}",
                description=f"Recently finished books for [{self.ServerNickName}]({serverURL})",
                color=self.embedColor or 0xe67e22
            )

            embed_message.add_field(name="Title", value=title, inline=False)
            embed_message.add_field(name="Finished Time", value=formatted_time)
            embed_message.add_field(name="Finished by User", value=username,
                                    inline=False)

            # Ensure URL is properly assigned
            if img_url and "https" in img_url:
                serverURL = img_url
            embed_message.url = f"{serverURL}/item/{bookID}"

            embed_message.set_footer(text=f"{s.bookshelf_traveller_footer} | {self.ServerNickName}")

            embeds.append(embed_message)

        return embeds

    @staticmethod
    async def embed_color_selector(color: int = 0):
        color = int(color)
        selected_color = 0xe67e22
        # Yellow
        if color == 1:
            selected_color = 0xf1c40f
        # Orange
        elif color == 2:
            selected_color = 0xe67e22
        # Purple
        elif color == 3:
            selected_color = 0x9b59b6
        # Turquoise
        elif color == 4:
            selected_color = 0x1abc9c
        # Red
        elif color == 5:
            selected_color = 0xe74c3c
        # Green
        elif color == 6:
            selected_color = 0x2ecc71

        return selected_color

    @tasks.loop(minutes=TASK_FREQUENCY)
    async def newBookTask(self):
        task_name = "new-book-check-execution"

        # Acquire lock
        lock_acquired = await acquire_task_lock(task_name, lock_duration_seconds=30)
        if not lock_acquired:
            logger.debug(f"Another instance is already running {task_name}, skipping...")
            return

        try:
            logger.info("Initializing new-book-check task!")

            search_result = await search_task_db(task="new-book-check")
            if not search_result:
                logger.warning("Task 'new-book-check' is active but setup returned no results. Stopping task.")
                self.newBookTask.stop()
                return

            # Load server nickname
            if not self.ServerNickName:
                await self.get_server_name_db()

            logger.debug("Found %s new-book tasks", len(search_result))

            for result in search_result:
                with c.bookshelf_token_context(result[3]):
                    channel_id = int(result[1])
                    if len(result) > 4 and result[4]:
                        self.ServerNickName = result[4]

                    logger.debug(f"Applying active admin token ({len(result[3])} chars)")

                    # --- Fetch list of new books
                    new_titles = await newBookList()
                    if not new_titles:
                        logger.info(f"No new books found for channel {channel_id}")
                        continue

                    if len(new_titles) > 10:
                        logger.warning("Found more than 10 titles")

                    # --- Generate embeds (must match titles)
                    embeds = await self.NewBookCheckEmbed(enable_notifications=True, items_added=new_titles)
                    if not embeds:
                        logger.warning("New books exist but no embeds were generated.")
                        continue

                    # Assert correct alignment
                    if len(new_titles) != len(embeds):
                        logger.error("Mismatch between new_titles and embeds. Duplicate prevention disabled for this run.")
                        continue

                    # --- Fetch the channel
                    channel_query = await self.bot.fetch_channel(channel_id)
                    if not channel_query:
                        logger.warning(f"Could not fetch channel {channel_id}")
                        continue

                    logger.debug(f"Found Channel: {channel_id}")
                    logger.debug(f"Attempting to send messages to channel: {channel_id}")

                    # ==========================
                    #   DEDUP FIX STARTS HERE
                    # ==========================

                    books_to_send = []
                    embeds_to_send = []

                    for idx, item in enumerate(new_titles):
                        book_id = item.get("id")

                        already_sent = await has_message_been_sent(channel_id, book_id, "new-book")

                        if not already_sent:
                            books_to_send.append(book_id)
                            embeds_to_send.append(embeds[idx])
                        else:
                            logger.debug(f"Skipping duplicate for book {book_id} in channel {channel_id}")

                    if not books_to_send:
                        logger.info(f"All new books already sent for channel {channel_id}")
                        continue

                    # --- Send notifications
                    if len(embeds_to_send) < 10:
                        await self.send_book_notification(
                            channel_query, "New books have been added to your library!",
                            embeds_to_send, books_to_send, edit=True)
                    else:
                        await channel_query.send(content="New books have been added to your library!")
                        for embed, item_id in zip(embeds_to_send, books_to_send, strict=True):
                            await self.send_book_notification(channel_query, None, [embed], [item_id])

                    logger.info(f"Sent {len(embeds_to_send)} new book notifications to channel {channel_id}")

                    # Mark books as sent **after** successful send
                    for book_id in books_to_send:
                        await mark_message_as_sent(channel_id, book_id, "new-book")

            logger.info("Successfully completed new-book-check task!")

        except Exception as e:
            logger.error(f"Error in newBookTask: {e}", exc_info=True)

        finally:
            await release_task_lock(task_name)
            logger.debug(f"Released lock for {task_name}")

    @tasks.loop(minutes=TASK_FREQUENCY)
    async def finishedBookTask(self):
        task_name = 'finished-book-check-execution'

        # Try to acquire lock
        lock_acquired = await acquire_task_lock(task_name, lock_duration_seconds=30)

        if not lock_acquired:
            logger.debug(f"Another instance is already running {task_name}, skipping...")
            return

        try:
            logger.info('Initializing Finished Book Task!')
            search_result = await search_task_db(task='finished-book-check')

            if search_result:
                for result in search_result:
                    with c.bookshelf_token_context(result[3]):
                        channel_id = int(result[1])
                        logger.info(f'Channel ID: {channel_id}')
                        if len(result) > 4 and result[4]:
                            self.ServerNickName = result[4]
                        logger.debug(f"Applying active admin token ({len(result[3])} chars)")

                        # Fetch finished books
                        book_list = await self.getFinishedBooks()
                        if not book_list:
                            logger.info('No finished books found for this channel.')
                            continue

                        embeds = await self.FinishedBookEmbeds(book_list)
                        if not embeds:
                            logger.warning("No embeds created despite having finished books")
                            continue

                        channel_query = await self.bot.fetch_channel(channel_id)
                        if not channel_query:
                            logger.warning(f"Could not fetch channel {channel_id}")
                            continue

                        logger.debug(f"Found Channel: {channel_id}")
                        logger.debug(f"Bot will now attempt to send a message to channel id: {channel_id}")

                        # Check message tracking to prevent duplicate notifications
                        books_to_send = []
                        for idx, item in enumerate(book_list):
                            book_id = item.get('libraryItemId')
                            already_sent = await has_message_been_sent(channel_id, book_id, 'finished-book')

                            if not already_sent:
                                books_to_send.append(idx)
                            else:
                                logger.debug(
                                    f"Skipping duplicate message for finished book {book_id} in channel {channel_id}")

                        # Send only unsent finished book notifications
                        if books_to_send:
                            embeds_to_send = [embeds[i] for i in books_to_send if i < len(embeds)]

                            item_ids = [book_list[i].get('libraryItemId')
                                        for i in books_to_send if i < len(embeds)]
                            if len(embeds_to_send) < 10:
                                await self.send_book_notification(
                                    channel_query, "These books have been recently finished in your library!",
                                    embeds_to_send, item_ids, edit=True)
                            else:
                                await channel_query.send(
                                    content="These books have been recently finished in your library!")
                                for embed, item_id in zip(embeds_to_send, item_ids, strict=True):
                                    await self.send_book_notification(channel_query, None, [embed], [item_id])

                            for idx in books_to_send:
                                if idx < len(embeds):
                                    await mark_message_as_sent(
                                        channel_id, book_list[idx].get('libraryItemId'), 'finished-book')

                            logger.info(f"Sent {len(embeds_to_send)} finished book notifications to channel {channel_id}")
                        else:
                            logger.info(f"All finished books already sent to channel {channel_id}, skipping message")

                logger.info("Successfully completed finished-book-check task!")

            else:
                logger.warning("Task 'finished-book-check' was active, but setup check failed.")
                self.finishedBookTask.stop()

        except Exception as e:
            logger.error(f"Error in finishedBookTask: {e}", exc_info=True)

        finally:
            # Always release the lock
            await release_task_lock(task_name)
            logger.debug(f"Released lock for {task_name}")

    # Slash Commands ----------------------------------------------------

    @app_commands.command(name="new-book-check",
                          description="Verify if a new book has been added to your library. Can be setup as a task.")
    @app_commands.describe(minutes="Lookback in minutes; does not affect the task interval.",
                           color="Override the new book check embed color.")
    async def newBookCheck(self, ctx: discord.Interaction, minutes: int = TASK_FREQUENCY,
                           color: Optional[str] = None):
        if color and minutes == TASK_FREQUENCY:
            self.embedColor = await self.embed_color_selector(color)
            await ctx.response.send_message("Successfully updated color!", ephemeral=True)
            return
        # Set server nickname
        await self.get_server_name_db(discord_id=ctx.user.id)

        await ctx.response.send_message(f'Searching for recently added books in given period of {minutes} minutes.', ephemeral=True)
        if color:
            self.embedColor = await self.embed_color_selector(color)
        items = await newBookList(minutes) or []
        embeds = await self.NewBookCheckEmbed(
            task_frequency=minutes, enable_notifications=False, items_added=items)
        if embeds:
            logger.info(f'Recent books found in given search period of {minutes} minutes!')
            paginator = PaginationView(
                embeds, ctx.user.id, files_for_page=page_covers([item.get('id') for item in items]))
            await paginator.send(ctx, ephemeral=True)
        else:
            await ctx.followup.send(f"No recent books found in given search period of {minutes} minutes.",
                           ephemeral=True)
            logger.info(f'No recent books found.')

    @app_commands.command(name='setup-tasks', description="Setup a task")
    @app_commands.guild_only()
    @app_commands.check(is_bot_owner)
    @app_commands.describe(task="The task you wish to setup", channel="Select a text channel",
                           user="Stored user the task executes as", server_name="Audiobookshelf server nickname",
                           color="Optional embed accent color")
    async def task_setup(self, ctx: discord.Interaction, task: str, channel: discord.TextChannel,
                         user: str, server_name: str, color: Optional[str] = None):
        task_name = ""
        success = False
        task_instruction = ''
        task_num = int(task)

        # Check if search_user_db is async or sync
        try:
            import inspect
            if inspect.iscoroutinefunction(search_user_db):
                user_result = await search_user_db(user=user)
            else:
                user_result = search_user_db(user=user)
        except Exception as e:
            logger.error(f"Error searching user db: {e}")
            await ctx.response.send_message("Failed to retrieve user information. Please check logs.", ephemeral=True)
            return

        if not user_result:
            await ctx.response.send_message("Failed to retrieve user information. Please check logs.", ephemeral=True)
            return
        token = user_result[0]

        match task_num:
            # New book check task
            case 1:
                task_name = 'new-book-check'
                task_command = '`/new-book-check disable_task: True`'
                task_instruction = f'Task is now active. To disable, use **{task_command}**'
                result = await insert_data(discord_id=ctx.user.id, channel_id=channel.id, task=task_name,
                                           server_name=server_name, token=token)

                if result:
                    success = True
                    if not self.newBookTask.is_running():
                        self.newBookTask.start()
                        logger.info('Successfully subscribed to new-book-check!')

            # Finished book check task
            case 2:
                task_name = 'finished-book-check'
                task_command = '`/remove-task task:finished-book-check`'
                task_instruction = f'Task is now active. To disable, use **{task_command}**'
                result = await insert_data(discord_id=ctx.user.id, channel_id=channel.id, task=task_name,
                                           server_name=server_name, token=token)

                if result:
                    success = True
                    if not self.finishedBookTask.is_running():
                        self.finishedBookTask.start()
                        logger.info('Successfully subscribed to finished-book-task!')

        if success:
            if color:
                self.embedColor = await self.embed_color_selector(int(color))
            await ctx.response.send_message(
                f"Successfully setup task **{task_name}** with channel **{channel.name}**. \nInstructions: {task_instruction}",
                ephemeral=True)

            await self.get_server_name_db(discord_id=ctx.user.id)
        else:
            await ctx.response.send_message(
                f"An error occurred while attempting to setup the task **{task_name}**. Most likely due to the task already being setup. "
                f"Please visit the logs for more information.", ephemeral=True)

    @app_commands.command(name='remove-task', description="Remove an active task from the task db.")
    @app_commands.check(is_bot_owner)
    @app_commands.describe(task="Active task and channel from the database")
    async def remove_task_command(self, ctx: discord.Interaction, task: str):
        result = await remove_task_db(db_id=task)
        if result:
            await ctx.response.send_message("Successfully removed task!", ephemeral=True)
        else:
            await ctx.response.send_message("Failed to remove task, please visit logs for additional details.", ephemeral=True)

    @app_commands.command(name="active-tasks", description="View active tasks related to you.")
    async def active_tasks_command(self, ctx: discord.Interaction):
        await ctx.response.defer(ephemeral=True)
        embeds = []
        success = False
        result = await search_task_db()
        if result:
            for discord_id, task, channel_id, server_name in result:
                channel = await self.bot.fetch_channel(channel_id)
                discord_user = await self.bot.fetch_user(discord_id)
                if channel and discord_user:
                    success = True
                    response = f"Channel: **{channel.name}**\nDiscord User: **{discord_user}**"
                    embed_message = Embed(
                        title="Task",
                        description="All Currently Active Tasks. *Note: this will pull for all channels and users.*",
                        color=ctx.user.accent_color
                    )
                    embed_message.add_field(name="Name", value=task)
                    embed_message.add_field(name="Discord Related Information", value=response)
                    embed_message.set_footer(text=s.bookshelf_traveller_footer)

                    embeds.append(embed_message)

            if success:
                paginator = PaginationView(embeds, ctx.user.id)
                await paginator.send(ctx, ephemeral=True)

        else:
            await ctx.followup.send("No currently active tasks found.", ephemeral=True)

    # Autocomplete Functions ---------------------------------------------
    @task_setup.autocomplete('task')
    async def auto_com_task(self, ctx: discord.Interaction, current: str):
        """Provide task options for autocomplete."""
        choices = [
            {"name": "new-book-check", "value": "1"},
            {"name": "finished-book-check", "value": "2"}
        ]
        return [app_commands.Choice(**choice) for choice in choices
                if current.casefold() in choice['name'].casefold()][:25]

    @remove_task_command.autocomplete('task')
    async def remove_task_auto_comp(self, ctx: discord.Interaction, current: str):
        """Provide user's active tasks for autocomplete."""
        choices = []
        if not await self.bot.is_owner(ctx.user):
            return []
        result = await search_task_db(discord_id=ctx.user.id)
        if result:
            for task, channel_id, db_id, token in result:
                channel = await self.bot.fetch_channel(channel_id)
                if channel:
                    response = f"{task} | {channel.name}"
                    choices.append({"name": response[:100], "value": str(db_id)})
        return [app_commands.Choice(**choice) for choice in choices
                if current.casefold() in choice['name'].casefold()][:25]

    @task_setup.autocomplete('color')
    @newBookCheck.autocomplete('color')
    async def color_embed_bookcheck(self, ctx: discord.Interaction, current: str):
        """Provide color options for embed customization."""
        choices = []
        count = 0
        colors = ['Default', 'Yellow', 'Orange', 'Purple', 'Turquoise', 'Red', 'Green']

        for color in colors:
            choices.append({"name": color, "value": str(count)})
            count += 1

        return [app_commands.Choice(**choice) for choice in choices
                if current.casefold() in choice['name'].casefold()][:25]

    @task_setup.autocomplete('user')
    async def user_search_task(self, ctx: discord.Interaction, current: str):
        """Provide stored users for task assignment autocomplete."""
        choices = []
        users_ = []
        if not await self.bot.is_owner(ctx.user):
            return []
        # Check if search_user_db is async or sync for compatibility
        try:
            import inspect
            if inspect.iscoroutinefunction(search_user_db):
                user_result = await search_user_db()
            else:
                user_result = search_user_db()
        except Exception as e:
            logger.error(f"Error searching user db: {e}")
            user_result = None

        if user_result:
            for user in user_result:
                username = user[0]

                if username not in users_:
                    users_.append(username)
                    choices.append({'name': username, 'value': username})

        return [app_commands.Choice(**choice) for choice in choices
                if current.casefold() in choice['name'].casefold()][:25]

    # Auto-start tasks on bot startup ---------------------------------

    @newBookTask.before_loop
    @finishedBookTask.before_loop
    async def wait_for_ready(self):
        await self.bot.wait_until_ready()

    async def tasks_startup(self):
        """
        Initialize tasks on bot startup if configured in database.
        Waits for database initialization before proceeding.
        """
        await self.bot.wait_until_ready()
        app_info = self.bot.application
        if app_info is None:
            app_info = await self.bot.application_info()
        owner = app_info.owner

        # Check for version updates
        version_result = await search_version_db()
        version_list = [v[1] for v in version_result]
        print("Saved Versions: ", version_result)
        print("Current Version: ", s.versionNumber)
        if s.versionNumber not in version_list:
            logger.warning("New version detected! To ensure this module functions properly remove any existing tasks!")
            await owner.send(
                f'New version detected! To ensure the task subscription module functions properly remove any existing tasks with command `/remove-task`! Current Version: **{s.versionNumber}**')
            await insert_version(s.versionNumber)

        # Check for configured tasks and auto-start
        result = await search_task_db(
            override_response="Initialized subscription task module, verifying if any tasks are enabled...")
        task_name = "new-book-check"
        task_list = []
        if result:
            logger.info('Subscription Task db was populated, initializing tasks...')
            for item in result:
                task = item[1]
                task_list.append(task)

                logger.debug(f"Tasks db search result: {task}")

            # Auto-start new book check task if configured
            if not self.newBookTask.is_running() and task_name in task_list:
                self.newBookTask.start()
                logger.info(
                    f"Enabling task: New Book Check on startup. Refresh rate set to {TASK_FREQUENCY} minutes.")
                # Send debug notification if enabled
                if s.DEBUG_MODE and s.INITIALIZED_MSG:
                    await owner.send(
                        f"Subscription Task db was populated, auto enabling tasks on startup. Refresh rate set to {TASK_FREQUENCY} minutes.")

            # Auto-start finished book check task if configured
            if not self.finishedBookTask.is_running() and 'finished-book-check' in task_list:
                self.finishedBookTask.start()
                logger.info(
                    f"Enabling task: Finished Book Check on startup. Refresh rate set to {TASK_FREQUENCY} minutes.")


async def setup(bot):
    await bot.add_cog(SubscriptionTask(bot))
