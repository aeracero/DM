import os
import asyncio
import logging

import discord
from discord.ext import commands

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["DISCORD_TOKEN"]

intents = discord.Intents.default()
intents.message_content = True  # 発言内容を読むため（Developer Portalで要ON）
intents.members = True          # 購読者のチャンネル閲覧権限を確認するため（要ON）
intents.presences = True        # ステータス（オンライン/退席中など）を読むため（要ON）


class ForwardBot(commands.Bot):
    async def setup_hook(self):
        await self.load_extension("cogs.forward_cog")
        await self.load_extension("cogs.status_cog")
        synced = await self.tree.sync()
        logging.info("Synced %d slash commands", len(synced))


bot = ForwardBot(
    command_prefix="!",
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),  # ボットの発言で誰にもメンション通知が飛ばないように
)


@bot.event
async def on_ready():
    logging.info("Logged in as %s (%s)", bot.user, bot.user.id)


if __name__ == "__main__":
    asyncio.run(bot.start(TOKEN))
