"""指定ユーザーの発言を購読者のDMに転送するCog。

データ構造 (data/subscriptions.json):
{
  "<guild_id>": {
    "<target_user_id>": [<subscriber_id>, ...]
  }
}
"""
import json
import os
import asyncio
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

DATA_PATH = Path(os.environ.get("DATA_DIR", "data")) / "subscriptions.json"
SETTINGS_PATH = Path(os.environ.get("DATA_DIR", "data")) / "settings.json"
MAX_FOLLOWS_PER_USER = 10


class ForwardCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.subs: dict[str, dict[str, list[int]]] = self._load(DATA_PATH)
        # ユーザーごとの設定 {"<user_id>": {"silent": bool}}（未設定ならサイレント）
        self.settings: dict[str, dict] = self._load(SETTINGS_PATH)

    # ---------- 保存・読み込み ----------
    @staticmethod
    def _load(path: Path) -> dict:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return {}

    @staticmethod
    def _write(path: Path, data: dict):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    async def _save(self):
        self._write(DATA_PATH, self.subs)

    async def _save_settings(self):
        self._write(SETTINGS_PATH, self.settings)

    def _following_of(self, guild_id: int, subscriber_id: int) -> list[int]:
        g = self.subs.get(str(guild_id), {})
        return [int(t) for t, s in g.items() if subscriber_id in s]

    # ---------- スラッシュコマンド ----------
    @app_commands.command(name="follow", description="指定ユーザーの発言をDMで受け取ります")
    @app_commands.guild_only()
    async def follow(self, interaction: discord.Interaction, user: discord.Member):
        if user.id == interaction.user.id:
            return await interaction.response.send_message("自分自身は指定できません。", ephemeral=True)
        if user.bot:
            return await interaction.response.send_message("ボットは指定できません。", ephemeral=True)

        async with self.lock:
            if len(self._following_of(interaction.guild_id, interaction.user.id)) >= MAX_FOLLOWS_PER_USER:
                return await interaction.response.send_message(
                    f"フォローできるのは最大{MAX_FOLLOWS_PER_USER}人までです。", ephemeral=True
                )
            lst = self.subs.setdefault(str(interaction.guild_id), {}).setdefault(str(user.id), [])
            if interaction.user.id in lst:
                return await interaction.response.send_message(
                    f"{user.display_name} さんはすでにフォロー中です。", ephemeral=True
                )
            lst.append(interaction.user.id)
            await self._save()

        await interaction.response.send_message(
            f"{user.display_name} さんの発言をDMに転送します。", ephemeral=True
        )

    @app_commands.command(name="unfollow", description="DM転送を停止します")
    @app_commands.guild_only()
    async def unfollow(self, interaction: discord.Interaction, user: discord.User):
        async with self.lock:
            g = self.subs.get(str(interaction.guild_id), {})
            lst = g.get(str(user.id), [])
            if interaction.user.id not in lst:
                return await interaction.response.send_message("そのユーザーはフォローしていません。", ephemeral=True)
            lst.remove(interaction.user.id)
            if not lst:
                g.pop(str(user.id), None)
            await self._save()
        await interaction.response.send_message(f"{user.mention} さんの転送を停止しました。", ephemeral=True)

    @app_commands.command(name="following", description="DM転送中のユーザー一覧")
    @app_commands.guild_only()
    async def following(self, interaction: discord.Interaction):
        ids = self._following_of(interaction.guild_id, interaction.user.id)
        if not ids:
            return await interaction.response.send_message("フォロー中のユーザーはいません。", ephemeral=True)
        lines = [f"• <@{i}>" for i in ids]
        await interaction.response.send_message("フォロー中:\n" + "\n".join(lines), ephemeral=True)

    @app_commands.command(name="silent", description="転送DMの通知のON/OFF（デフォルトは通知なし）")
    @app_commands.describe(enabled="True: 通知なしで届く / False: 普通に通知が来る")
    async def silent(self, interaction: discord.Interaction, enabled: bool):
        async with self.lock:
            self.settings.setdefault(str(interaction.user.id), {})["silent"] = enabled
            await self._save_settings()
        state = "通知なし（サイレント）" if enabled else "通知あり"
        await interaction.response.send_message(f"転送DMを **{state}** に設定しました。", ephemeral=True)

    # ---------- 転送処理 ----------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot:
            return
        subscriber_ids = self.subs.get(str(message.guild.id), {}).get(str(message.author.id))
        if not subscriber_ids:
            return

        embed = self._build_embed(message)

        for sid in list(subscriber_ids):
            member = message.guild.get_member(sid)
            if member is None:
                try:
                    member = await message.guild.fetch_member(sid)
                except discord.NotFound:
                    continue  # サーバーを抜けた購読者はスキップ

            # 購読者が見られないチャンネルの発言は転送しない
            if not message.channel.permissions_for(member).read_messages:
                continue

            try:
                silent = self.settings.get(str(sid), {}).get("silent", True)
                await member.send(embed=embed, silent=silent)
            except discord.Forbidden:
                pass  # DM拒否中
            except discord.HTTPException:
                pass

    @staticmethod
    def _build_embed(message: discord.Message) -> discord.Embed:
        content = message.content or "*（本文なし）*"
        if len(content) > 4000:
            content = content[:4000] + "…"

        embed = discord.Embed(description=content, color=0x5865F2, timestamp=message.created_at)
        embed.set_author(name=message.author.display_name, icon_url=message.author.display_avatar.url)
        embed.add_field(
            name="場所",
            value=f"{message.guild.name} / {message.channel.mention}\n[メッセージへ移動]({message.jump_url})",
            inline=False,
        )

        images = [a for a in message.attachments if a.content_type and a.content_type.startswith("image/")]
        if images:
            embed.set_image(url=images[0].url)
        others = [a for a in message.attachments if a not in images[:1]]
        if others:
            embed.add_field(
                name="添付ファイル",
                value="\n".join(f"[{a.filename}]({a.url})" for a in others[:5]),
                inline=False,
            )
        if message.stickers:
            embed.add_field(name="スタンプ", value=", ".join(s.name for s in message.stickers), inline=False)
        return embed


async def setup(bot: commands.Bot):
    await bot.add_cog(ForwardCog(bot))
