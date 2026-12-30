import asyncio
import logging
import os
import sys
import time
from datetime import datetime

import discord
from discord.ext import commands
import pytz
from dotenv import load_dotenv

import bookshelfAPI as c
import settings
from subscription_task import conn_test
from settings_watcher import SettingsWatcher, reload_bot_components
from voice_adapter import VoiceAdapter

load_dotenv()
logger = logging.getLogger("bot")
MULTI_USER = settings.MULTI_USER
DEBUG_MODE = settings.DEBUG_MODE
INITIALIZED_MSG = settings.INITIALIZED_MSG
EPHEMERAL_OUTPUT = settings.EPHEMERAL_OUTPUT
timeZone = pytz.timezone(settings.TIMEZONE)


def log_startup():
    console_handler = logger.handlers[0]
    original_formatter = console_handler.formatter
    # Print Startup Time
    current_time = datetime.now(timeZone)

    # Remove the formatter temporarily to log without any format
    console_handler.setFormatter(None)
    logger.info(f'Bot is Starting Up! | Startup Time: {current_time}')

    if settings.CLIENT_ID:
        CLIENT_ID = settings.CLIENT_ID
        invite_url = f"Bot Invite Link: https://discord.com/oauth2/authorize?client_id={CLIENT_ID}&permissions=277062405120&integration_type=0&scope=bot"
        logger.info(invite_url)

    logger.info(settings.bookshelf_startup_msg)

    # Restore original Formatting
    console_handler.setFormatter(original_formatter)
    logger.info(f'Starting up bookshelf traveller {settings.versionNumber}')
    logger.warning('Please wait for this process to finish prior to use, you have been warned!')

    # Print current config if value is present
    logger.info("Current config to follow!")
    # Should initial msg be sent
    logger.info(f"Initialization MSGs Enabled: {INITIALIZED_MSG}")
    for key, value in settings.current_config.items():
        if value != '' and value is not None:
            logger.info(f"{key}: {value}")


class BookshelfBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.default())
        self.voice_adapter = VoiceAdapter(self)
        self.settings_watcher = None
        self._startup_lock = asyncio.Lock()
        self._startup_complete = False

    async def setup_hook(self):
        admin = await conn_test()
        extensions = ['default_commands', 'context-menus', 'subscription_task', 'wishlist', 'audio']
        if admin and not MULTI_USER:
            extensions.append('administration')
        if MULTI_USER:
            extensions.append('multi_user')
        for extension in extensions:
            await self.load_extension(extension)
        await self.tree.sync()
        logger.info("Extensions loaded; waiting for the gateway.")

    async def on_ready(self):
        try:
            async with self._startup_lock:
                if self._startup_complete or self.is_closed():
                    return
                env_file = os.path.join(os.path.dirname(__file__), '.env')
                if not os.path.exists(env_file):
                    env_file = '.env'
                self.settings_watcher = SettingsWatcher(env_file, reload_bot_components)
                self.settings_watcher.start()

                logger.info('Bot is ready. Logged in as %s', self.user)
                if settings.EXPERIMENTAL:
                    logger.warning('EXPERIMENTAL FEATURES ENABLED!')
                app_info = self.application
                if app_info is None:
                    app_info = await self.application_info()
                owner = app_info.owner

                if MULTI_USER:
                    import multi_user as mu
                    user_token = os.getenv('bookshelfToken')
                    user_info = c.bookshelf_user_login(token=user_token)
                    username = user_info['username']
                    if username != '':
                        mu.insert_data(discord_id=owner.id, user=username, token=user_token)
                        if not DEBUG_MODE and INITIALIZED_MSG:
                            await owner.send(f'Bot is ready. Logged in as {self.user}. ABS user: {username} signed in.')
                            os.environ['INITIALIZED_MSG'] = 'False'
                    else:
                        await owner.send("No initial user registered, please use '/login' to register a user.")
                elif not DEBUG_MODE and INITIALIZED_MSG:
                    await owner.send(f'Bot is ready. Logged in as {self.user}.')
                    os.environ['INITIALIZED_MSG'] = 'False'
                self._startup_complete = True
                logger.info('Bot has finished loading, it is now safe to use! :)')
        except Exception:
            await self.close()
            raise

    async def close(self):
        async with self._startup_lock:
            if self.settings_watcher is not None:
                self.settings_watcher.stop()
                self.settings_watcher = None
        await super().close()


bot = BookshelfBot()


if __name__ == '__main__':
    log_startup()
    server_status_code = c.bookshelf_test_connection()
    if server_status_code != 200:
        logger.warning('Issue connecting to Audiobookshelf; status=%s', server_status_code)
        time.sleep(0.5)
        sys.exit(1)
    bot.run(settings.DISCORD_TOKEN)
