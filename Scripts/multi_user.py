import os
import logging
import sqlite3
import asyncio

import discord
from discord import app_commands
from discord.ext import commands

import bookshelfAPI as c
from utils import ownership_check


logger = logging.getLogger("bot")

# Create new relative path
db_path = 'db/user_info.db'
os.makedirs(os.path.dirname(db_path), exist_ok=True)

# Initialize sqlite3 connection

conn = sqlite3.connect(db_path)
cursor = conn.cursor()


def table_create():
    cursor.execute('''
CREATE TABLE IF NOT EXISTS users (
id INTEGER PRIMARY KEY,
user TEXT NOT NULL,
token TEXT NOT NULL UNIQUE,
discord_id INTEGER NOT NULL,
UNIQUE(user, token)
)
                        ''')


# Initialize table
logger.info("Initializing Sqlite DB")
table_create()


def insert_data(user: str, token: str, discord_id: int):
    try:
        cursor.execute('''
        INSERT INTO users (user, token, discord_id) VALUES (?, ?, ?)''',
                       (str(user), str(token), int(discord_id)))
        conn.commit()
        logger.info(f"Inserted: {user} with token and discord_id")
        return True
    except sqlite3.IntegrityError:
        logger.warning(f"Failed to insert: {user}. User or token already exists.")
        return False


# Function to search for a specific user and token
def search_user_db(discord_id=0, user='', token=''):
    logger.info('Initializing sqlite db search')
    if discord_id != 0 and user == '':
        logger.info('Searching db using discord ID')
        cursor.execute('''
        SELECT token, user FROM users WHERE discord_id = ?
        ''', (discord_id,))
        rows = cursor.fetchall()
        option = 1

    elif token != '':
        logger.info('Searching db using ABS token')
        cursor.execute('''
                SELECT user FROM users WHERE token = ?
                ''', (token,))
        rows = cursor.fetchone()
        option = 2

    elif discord_id != 0 and user != '':
        logger.info('Searching db using discord ID and user')
        cursor.execute('''
                SELECT token FROM users WHERE discord_id = ? AND user = ?
                ''', (discord_id, user))
        rows = cursor.fetchone()
        option = 3
    elif user != '':
        logger.info('Searching db using user')
        cursor.execute('''SELECT token FROM users WHERE user = ?''', (user,))
        rows = cursor.fetchone()
        option = 4

    else:
        logger.info('Searching db for user and token using no arguments')
        cursor.execute('''SELECT user, token FROM users''')

        rows = cursor.fetchall()
        option = 5

    if rows:
        logger.info(f'Successfully found query using option: {option}')
    else:
        logger.warning('Query returned null, an error may follow.')

    return rows


def remove_user_db(user: str):
    logger.warning(f'Attempting to delete user {user} from db!')
    try:
        cursor.execute("DELETE FROM users WHERE user = ?", (user,))
        conn.commit()
        logger.info(f"Successfully deleted user {user} from db!")
        return True
    except sqlite3.Error as e:
        logger.error(f"Error while attempting to delete {user}: {e}")
        return False


PLAYBACK_MESSAGE = "Cannot perform login during playback, please use the /stop command and try again."


def playback_active(interaction):
    return interaction.guild is not None and interaction.guild.voice_client is not None


class UserLoginModal(discord.ui.Modal, title="User Login"):
    username = discord.ui.TextInput(label="Username", custom_id="modal_username", placeholder="username")
    password = discord.ui.TextInput(label="Password", custom_id="modal_password", placeholder="password")

    def __init__(self, cog, discord_id):
        super().__init__()
        self.cog = cog
        self.discord_id = discord_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.discord_id or not await ownership_check(interaction):
            await interaction.response.send_message("You don't have permission to log in.", ephemeral=True)
            return False
        return True

    async def on_submit(self, interaction):
        if playback_active(interaction):
            await interaction.response.send_message(PLAYBACK_MESSAGE, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            info = await asyncio.to_thread(c.bookshelf_user_login, str(self.username), str(self.password))
        except Exception:
            await interaction.followup.send("Login attempt failed! Please try again.", ephemeral=True)
            return
        if not info or not info.get("type") or not info.get("username") or not info.get("token"):
            await interaction.followup.send("Login attempt failed! Please try again.", ephemeral=True)
            return
        # Playback can have started while the external authorization was pending.
        if playback_active(interaction):
            await interaction.followup.send(PLAYBACK_MESSAGE, ephemeral=True)
            return
        username = info["username"]
        row = search_user_db(self.discord_id, username)
        if row:
            token = str(row[0])
            if token == os.environ.get('bookshelfToken'):
                await interaction.followup.send(
                    content=f"login already registered, registration tied to abs user: {username}", ephemeral=True)
                return
            message = f"Successfully logged in as {username}."
        else:
            token = info["token"]
            if not insert_data(username, token, self.discord_id):
                await interaction.followup.send("Login attempt failed! Please try again.", ephemeral=True)
                return
            message = f"Successfully logged in as {username}, type: {info['type']}"
        os.environ['bookshelfToken'] = token
        await interaction.followup.send(content=message, ephemeral=True)
        await self.cog.update_administration(interaction, info["type"])


class MultiUser(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def update_administration(self, interaction, user_type):
        if user_type in ("admin", "root"):
            await interaction.followup.send(
                "Logged in as ABS ADMIN, loading administration module! Important, you may have to reload discord!",
                ephemeral=True)
            if "administration" not in self.bot.extensions:
                try:
                    await self.bot.load_extension("administration")
                    await self.bot.tree.sync()
                except (commands.ExtensionError, discord.HTTPException):
                    logger.warning("Unable to load administration module")
        else:
            await interaction.followup.send("Important changing users may require reloading discord!", ephemeral=True)
            if "administration" in self.bot.extensions:
                try:
                    await self.bot.unload_extension("administration")
                    await self.bot.tree.sync()
                except (commands.ExtensionError, discord.HTTPException):
                    logger.warning("Unable to unload administration module")

    @app_commands.command(name="login", description="Login into ABS")
    @app_commands.check(ownership_check)
    async def user_login(self, interaction: discord.Interaction):
        if playback_active(interaction):
            await interaction.response.send_message(PLAYBACK_MESSAGE, ephemeral=True)
            return
        await interaction.response.send_modal(UserLoginModal(self, interaction.user.id))

    @app_commands.command(name="select", description="log a user in via db pull")
    @app_commands.describe(user="Select from previously logged in users.")
    @app_commands.check(ownership_check)
    async def user_select_db(self, interaction: discord.Interaction, user: str):
        if playback_active(interaction):
            await interaction.response.send_message(PLAYBACK_MESSAGE, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        row = search_user_db(user=user)
        if not row:
            await interaction.followup.send("Error occured, please try again later.", ephemeral=True)
            return
        token = row[0]
        try:
            info = await asyncio.to_thread(c.bookshelf_user_login, token=token)
        except Exception:
            info = None
        if not info or info.get('username') != user or not info.get('type'):
            await interaction.followup.send("Error occured, please try again later.", ephemeral=True)
            return
        if playback_active(interaction):
            await interaction.followup.send(PLAYBACK_MESSAGE, ephemeral=True)
            return
        if token == os.environ.get('bookshelfToken'):
            await interaction.followup.send(content=f"user: {user} already logged in.", ephemeral=True)
            return
        os.environ['bookshelfToken'] = token
        await interaction.followup.send(content=f'Successfully logged in as user {user}', ephemeral=True)
        await self.update_administration(interaction, info['type'])

    @app_commands.command(name="remove-user", description="Remove a user from the Bookshelf-Traveller database.")
    @app_commands.describe(user="Select which user to remove")
    async def remove_db_user(self, interaction: discord.Interaction, user: str):
        if remove_user_db(user):
            await interaction.response.send_message(f'Successfully deleted user: {user} from database!', ephemeral=True)
        else:
            await interaction.response.send_message(f'Failed to delete user {user} from database!', ephemeral=True)

    @app_commands.command(name="user", description="Display the currently logged in ABS user")
    @app_commands.guild_only()
    async def user_check(self, interaction: discord.Interaction):
        token = os.getenv('bookshelfToken')
        row = search_user_db(token=token) if token else None
        if row:
            await interaction.response.send_message(content=f"user **{row[0]}** is currently logged in.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not token:
            await interaction.followup.send("Error occured, please visit logs for details and try again later.", ephemeral=True)
            return
        try:
            info = await asyncio.to_thread(c.bookshelf_user_login, token=token)
        except Exception:
            info = None
        username = info.get('username', '') if info else ''
        if username and insert_data(username, token, interaction.user.id):
            await interaction.followup.send(content=f"user **{username}** is currently logged in.", ephemeral=True)
        else:
            await interaction.followup.send("Error occured, please visit logs for details and try again later.", ephemeral=True)

    def user_choices(self, current):
        rows = search_user_db()
        return [app_commands.Choice(name=row[0], value=row[0])
                for row in rows if current.casefold() in row[0].casefold()][:25]

    @user_select_db.autocomplete("user")
    async def selected_user_autocomplete(self, interaction: discord.Interaction, current: str):
        if not await ownership_check(interaction):
            return []
        return self.user_choices(current)

    @remove_db_user.autocomplete("user")
    async def user_search_autocomplete(self, interaction: discord.Interaction, current: str):
        return self.user_choices(current)


async def setup(bot):
    await bot.add_cog(MultiUser(bot))
