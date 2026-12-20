"""自分のステータスが変わったら、指定した相手のDMにお知らせするCog。

- 設定できるのは自分のステータスの通知だけ
- ステータスがすぐ戻る「ちらつき」を避けるため、変化してから DEBOUNCE_SEC 秒
  同じ状態が続いたときだけ送る

データ (data/status_settings.json):
{ "<owner_id>": {"enabled": bool, "recipients": [id, ...], "silent": bool, "message": str} }
enabled=True のとき本人のDMにも届く。recipients に入れた相手には enabled に関係なく届く。
"""
import json
import os
import asyncio
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

SETTINGS_PATH = Path(os.environ.get("DATA_DIR", "data")) / "status_settings.json"
DEBOUNCE_SEC = 0  # 0 = リアルタイム。ちらつきが気になるなら 10〜30 に
MAX_RECIPIENTS = 10
NOTIFY_OFFLINE = False  # オフラインになったときも知らせるなら True

STATUS_LABEL = {
    discord.Status.online: ("🟢", "オンライン"),
    discord.Status.idle: ("🌙", "退席中"),
    discord.Status.dnd: ("⛔", "取り込み中"),
    discord.Status.offline: ("⚫", "オフライン"),
    discord.Status.invisible: ("⚫", "オフライン"),
}


def _norm(status: discord.Status) -> discord.Status:
    return discord.Status.offline if status == discord.Status.invisible else status


class StatusCog(commands.Cog):
    group = app_commands.Group(name="statusdm", description="自分のステータス変化をDMでお知らせ")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.settings: dict[str, dict] = self._load()
        self.last_sent: dict[int, discord.Status] = {}   # owner_id -> 最後に知らせた状態
        self.pending: dict[int, asyncio.Task] = {}        # owner_id -> 待機中のタスク

    # ---------- 保存・読み込み ----------
    def _load(self) -> dict:
        if SETTINGS_PATH.exists():
            try:
                return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        return {}

    def _save(self):
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_PATH)

    def _conf(self, user_id: int) -> dict:
        return self.settings.setdefault(
            str(user_id), {"enabled": False, "recipients": [], "silent": False, "message": ""}
        )

    # ---------- スラッシュコマンド ----------
    @group.command(name="add", description="ステータス変化を知らせる相手を追加")
    async def add(self, interaction: discord.Interaction, user: discord.User):
        if user.bot or user.id == interaction.user.id:
            return await interaction.response.send_message("その相手は追加できません。", ephemeral=True)
        async with self.lock:
            conf = self._conf(interaction.user.id)
            if user.id in conf["recipients"]:
                return await interaction.response.send_message("すでに追加されています。", ephemeral=True)
            if len(conf["recipients"]) >= MAX_RECIPIENTS:
                return await interaction.response.send_message(
                    f"追加できるのは最大{MAX_RECIPIENTS}人までです。", ephemeral=True)
            conf["recipients"].append(user.id)
            self._save()
        await interaction.response.send_message(
            f"{user.display_name} さんに、あなたのステータス変化をDMで知らせます。", ephemeral=True)

    @group.command(name="remove", description="知らせる相手から外す")
    async def remove(self, interaction: discord.Interaction, user: discord.User):
        async with self.lock:
            conf = self._conf(interaction.user.id)
            if user.id not in conf["recipients"]:
                return await interaction.response.send_message("その人は追加されていません。", ephemeral=True)
            conf["recipients"].remove(user.id)
            self._save()
        await interaction.response.send_message(f"{user.display_name} さんを外しました。", ephemeral=True)

    @group.command(name="list", description="知らせる相手と設定を表示")
    async def list_(self, interaction: discord.Interaction):
        conf = self._conf(interaction.user.id)
        who = "\n".join(f"• <@{i}>" for i in conf["recipients"]) or "（なし）"
        text = (f"自分のDMへの通知: **{'ON' if conf['enabled'] else 'OFF'}** / "
                f"サイレント: **{'ON' if conf['silent'] else 'OFF'}**\n"
                f"ひとこと: {conf['message'] or '（なし）'}\n相手:\n{who}")
        await interaction.response.send_message(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="toggle", description="自分のステータス変化を自分のDMで受け取るON/OFF")
    async def toggle(self, interaction: discord.Interaction, enabled: bool):
        async with self.lock:
            self._conf(interaction.user.id)["enabled"] = enabled
            self._save()
        await interaction.response.send_message(
            f"自分のDMへのステータス通知を **{'ON' if enabled else 'OFF'}** にしました。", ephemeral=True)

    @group.command(name="silent", description="相手に届くDMを通知なしにするか")
    async def silent(self, interaction: discord.Interaction, enabled: bool):
        async with self.lock:
            self._conf(interaction.user.id)["silent"] = enabled
            self._save()
        state = "通知なし（サイレント）" if enabled else "通知あり"
        await interaction.response.send_message(f"お知らせDMを **{state}** にしました。", ephemeral=True)

    @group.command(name="message", description="お知らせに添える一言（空欄で削除）")
    async def message(self, interaction: discord.Interaction, text: str | None = None):
        async with self.lock:
            self._conf(interaction.user.id)["message"] = (text or "")[:200]
            self._save()
        await interaction.response.send_message(
            f"一言を「{text}」に設定しました。" if text else "一言を削除しました。", ephemeral=True)

    # ---------- ステータス変化の検知 ----------
    @commands.Cog.listener()
    async def on_presence_update(self, before: discord.Member, after: discord.Member):
        # 同じ人が複数サーバーにいると何度も呼ばれるが、owner_id単位でまとめて処理する
        conf = self.settings.get(str(after.id))
        if not conf or not (conf.get("enabled") or conf.get("recipients")):
            return
        if _norm(before.status) == _norm(after.status):
            return

        if DEBOUNCE_SEC <= 0:
            # リアルタイム: 待たずに即送信（キャンセルしない）
            asyncio.create_task(self._announce(after, before.status))
            return

        old = self.pending.pop(after.id, None)
        if old:
            old.cancel()
        self.pending[after.id] = asyncio.create_task(self._announce_later(after, before.status))

    async def _announce_later(self, member: discord.Member, before_status: discord.Status):
        try:
            await asyncio.sleep(DEBOUNCE_SEC)
        except asyncio.CancelledError:
            return
        self.pending.pop(member.id, None)
        await self._announce(member, before_status)

    async def _announce(self, member: discord.Member, before_status: discord.Status):
        # 最新状態を取り直す
        current = member.guild.get_member(member.id) or member
        status = _norm(current.status)
        if self.last_sent.get(member.id) == status:
            return
        prev = self.last_sent.get(member.id, _norm(before_status))
        self.last_sent[member.id] = status
        # オフラインから戻ったときだけは必ずサイレント
        back_from_offline = prev == discord.Status.offline and status != discord.Status.offline
        if status == discord.Status.offline and not NOTIFY_OFFLINE:
            return  # オフラインは知らせない（記録だけして、戻ったときは知らせる）

        conf = self.settings.get(str(member.id), {})
        embed = self._build_embed(current, conf)
        targets = list(conf.get("recipients", []))
        if conf.get("enabled"):
            targets.insert(0, member.id)  # 本人のDM
        for rid in dict.fromkeys(targets):
            user = self.bot.get_user(rid)
            if user is None:
                try:
                    user = await self.bot.fetch_user(rid)
                except discord.HTTPException:
                    continue
            try:
                await user.send(
                    content=f"<@{member.id}>",
                    embed=embed,
                    silent=conf.get("silent", False) or back_from_offline,
                    allowed_mentions=discord.AllowedMentions(users=[discord.Object(member.id)]),
                )
            except discord.HTTPException:
                pass  # DM拒否中など

    @staticmethod
    def _build_embed(member: discord.Member, conf: dict) -> discord.Embed:
        emoji, label = STATUS_LABEL.get(member.status, ("⚫", str(member.status)))
        embed = discord.Embed(color=0x99AAB5, timestamp=discord.utils.utcnow())
        embed.set_author(name=f"{member.display_name} さんが {emoji} {label} になりました",
                         icon_url=member.display_avatar.url)

        custom = next((a for a in member.activities if isinstance(a, discord.CustomActivity)), None)
        if custom and (custom.name or custom.emoji):
            embed.add_field(name="カスタムステータス",
                            value=f"{custom.emoji or ''} {custom.name or ''}".strip(), inline=False)
        if conf.get("message"):
            embed.add_field(name="ひとこと", value=conf["message"], inline=False)
        return embed


async def setup(bot: commands.Bot):
    await bot.add_cog(StatusCog(bot))
