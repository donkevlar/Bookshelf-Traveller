import discord
from discord import app_commands
from discord.ext import commands


class ContextMenus(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.repeat_menu = app_commands.ContextMenu(name="Repeat", callback=self.repeat)

    async def cog_load(self):
        self.bot.tree.add_command(self.repeat_menu)

    async def cog_unload(self):
        if self.bot.tree.get_command("Repeat", type=discord.AppCommandType.message) is self.repeat_menu:
            self.bot.tree.remove_command("Repeat", type=discord.AppCommandType.message)

    async def repeat(self, interaction: discord.Interaction, message: discord.Message):
        await interaction.response.send_message(message.content)


async def setup(bot):
    await bot.add_cog(ContextMenus(bot))
