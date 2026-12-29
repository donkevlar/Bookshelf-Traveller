import logging
import os
from contextlib import closing

import discord
from discord import app_commands
from discord.ext import commands

import bookshelfAPI as c
import settings as s
from utils import ownership_check

logger = logging.getLogger("bot")
EPHEMERAL_OUTPUT = s.EPHEMERAL_OUTPUT


class ABSAdmin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="user-search",
                          description="Searches for a specific user, case sensitive")
    @app_commands.check(ownership_check)
    @app_commands.describe(name="enter a valid username")
    async def search_user(self, interaction: discord.Interaction, name: str):
        try:
            result = await c.bookshelf_search_users(name)
            if result is None or not result[0]:
                await interaction.response.send_message(
                    "Could not find that user, try a different name or make sure that it is spelt correctly.",
                    ephemeral=EPHEMERAL_OUTPUT)
                return
            isFound, username, user_id, last_seen, isActive = result
            formatted_data = f'Last Seen: {last_seen}\nis Active: {isActive}\n'
            embed_message = discord.Embed(
                title=f"User Info | {username}",
                description=f"User information for {username}",
                color=interaction.user.accent_color)
            embed_message.add_field(name="Username", value=username, inline=False)
            embed_message.add_field(name="User ID", value=user_id, inline=False)
            embed_message.add_field(name="General Information", value=formatted_data, inline=False)
            await interaction.response.send_message(embed=embed_message, ephemeral=EPHEMERAL_OUTPUT)
            logger.info(' Successfully sent command: search_user')
        except Exception as e:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "Could not complete this at the moment, please try again later.", ephemeral=EPHEMERAL_OUTPUT)
            else:
                await interaction.response.send_message(
                    "Could not complete this at the moment, please try again later.", ephemeral=EPHEMERAL_OUTPUT)
            logger.warning('Error occurred in search_user: %s', e)

    @app_commands.command(name="add-user",
                          description="Will create a user, user types: 'admin', 'guest', 'user' | Default = user")
    @app_commands.check(ownership_check)
    @app_commands.describe(name="enter a valid username",
                           password="enter a unique password, note: CHANGE THIS LATER",
                           user_type="select user type", email="enter a valid email address")
    async def add_user(self, interaction: discord.Interaction, name: str, password: str,
                       user_type: str, email: str = None):
        try:
            user_id, c_username = await c.bookshelf_create_user(name, password, user_type, email=email)
            await interaction.response.send_message(
                f"Successfully Created User: {c_username} with ID: {user_id}", ephemeral=True)
            app_info = interaction.client.application
            if app_info is None:
                app_info = await interaction.client.application_info()
            await app_info.owner.send(
                f'User Created: {c_username}, with ID: {user_id}. Command issued by {interaction.user}')
            logger.info(' Successfully sent command: add-user')
        except Exception as e:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "Could not complete this at the moment, please try again later.", ephemeral=True)
            else:
                await interaction.response.send_message(
                    "Could not complete this at the moment, please try again later.", ephemeral=True)
            logger.warning('Error occurred in add-user: %s', e)

    @app_commands.command(name="book-list-csv",
                          description="Get complete list of items in a given library, outputs a csv")
    @app_commands.check(ownership_check)
    @app_commands.describe(library_name="enter a valid library name")
    async def library_csv_booklist(self, interaction: discord.Interaction, library_name: str):
        await interaction.response.defer(ephemeral=True)
        try:
            await c.bookshelf_library_csv(library_name)
            file_path = os.path.join(os.getcwd(), 'books.csv')
            with closing(discord.File(file_path)) as csv_file:
                await interaction.followup.send(file=csv_file, ephemeral=EPHEMERAL_OUTPUT)
            logger.info(' Successfully sent command: book-list-csv')
        except Exception as e:
            await interaction.followup.send(
                "Could not complete this at the moment, please try again later.", ephemeral=EPHEMERAL_OUTPUT)
            logger.warning('Error occurred in book-list-csv: %s', e)

    @app_commands.command(name="test-connection",
                          description="test the connection between this bot and the audiobookshelf server, "
                                      "optionally can place any url")
    @app_commands.check(ownership_check)
    async def test_server_connection(self, interaction: discord.Interaction):
        try:
            status = c.bookshelf_test_connection()
            await interaction.response.send_message(
                f"Successfully connected to {os.getenv('bookshelfURL')} with status: {status}",
                ephemeral=EPHEMERAL_OUTPUT)
            logger.info(' Successfully sent command: test-connection')
        except Exception as e:
            logger.warning('Error occurred in test-connection: %s', e)

    @library_csv_booklist.autocomplete("library_name")
    async def autocomplete_library_csv(self, interaction: discord.Interaction, current: str):
        library_data = await c.bookshelf_libraries()
        return [app_commands.Choice(name=name, value=library_id)
                for name, (library_id, audiobooks_only) in library_data.items()
                if current.casefold() in name.casefold()][:25]

    @search_user.autocomplete("name")
    async def user_search_autocomplete(self, interaction: discord.Interaction, current: str):
        result = await c.bookshelf_search_users(current)
        if result is None or not result[0]:
            return []
        username = result[1]
        if current.casefold() in username.casefold():
            return [app_commands.Choice(name=username, value=username)]
        return []

    @add_user.autocomplete("user_type")
    async def autocomplete_user_search_type(self, interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=name, value=value)
                for name, value in [("User", "user"), ("Guest", "guest")]
                if current.casefold() in name.casefold()][:25]


async def setup(bot):
    await bot.add_cog(ABSAdmin(bot))
