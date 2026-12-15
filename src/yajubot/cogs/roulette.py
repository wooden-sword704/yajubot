"""ルーレット機能を提供する Cog。"""

from __future__ import annotations

from typing import Any

import asyncio
import io
import logging
import random
import re
import time
import weakref

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from yajubot.bot import YajuBot
from yajubot.cogs.proxy import can_manage_bot
from yajubot.ratelimit import safe_discord_call
from yajubot.storage import RouletteCandidateRecord, RouletteRecord, is_user_allowed_in_guild

logger = logging.getLogger(__name__)

_ROULETTE_MESSAGEABLE_CHANNEL_TYPES = (
    discord.TextChannel,
    discord.Thread,
    discord.VoiceChannel,
    discord.StageChannel,
)

_DURATION_RE = re.compile(
    r"^\s*(?:(\d+)\s*(?:w|週|週間))?\s*(?:(\d+)\s*(?:d|日))?\s*(?:(\d+)\s*(?:h|時間))?\s*(?:(\d+)\s*(?:m|分))?\s*$",
    re.IGNORECASE,
)


def parse_duration_minutes(raw: str) -> int | None:
    """時間制限文字列を分単位にパースする（1分〜1週間 = 10080分）。"""
    text = raw.strip()
    if not text:
        return None
    if text.isdigit():
        minutes = int(text)
    else:
        m = _DURATION_RE.match(text)
        if not m or not any(m.groups()):
            return None
        w = int(m.group(1) or 0)
        d = int(m.group(2) or 0)
        h = int(m.group(3) or 0)
        mins = int(m.group(4) or 0)
        minutes = w * 7 * 24 * 60 + d * 24 * 60 + h * 60 + mins
    if 1 <= minutes <= 10080:
        return minutes
    return None


def build_roulette_embed(
    roulette: RouletteRecord,
    candidates: list[RouletteCandidateRecord],
) -> discord.Embed:
    """ルーレット公開用の Embed を生成する。"""
    if roulette.status == "open":
        status_label = "募集中"
        color = discord.Color.green()
    elif roulette.status == "waiting_start":
        status_label = "募集終了（開始待ち）"
        color = discord.Color.gold()
    else:
        status_label = "募集終了"
        color = discord.Color.dark_grey()

    display_title = roulette.title or f"ルーレット #{roulette.id}"
    embed = discord.Embed(
        title=f"{display_title}（{status_label}）",
        description=roulette.description or "候補を追加してルーレットに参加しよう(提案)",
        color=color,
    )
    embed.add_field(name="オーナー", value=f"<@{roulette.owner_id}>", inline=True)
    embed.add_field(
        name="1人あたり上限", value=f"{roulette.max_per_user}個", inline=True
    )
    embed.add_field(
        name="文字数上限", value=f"{roulette.max_length}文字", inline=True
    )
    embed.add_field(
        name="締切",
        value=f"<t:{roulette.deadline_ts}:F> (<t:{roulette.deadline_ts}:R>)",
        inline=False,
    )
    if candidates:
        preview_lines = [
            f"`{i}.` {c.text} (<@{c.user_id}>)"
            for i, c in enumerate(candidates[:15], start=1)
        ]
        if len(candidates) > 15:
            preview_lines.append(f"...ほか {len(candidates) - 15} 件")
        cand_text = "\n".join(preview_lines)
        if len(cand_text) > 1000:
            cand_text = cand_text[:997] + "..."
    else:
        cand_text = "（まだ候補が）ないです"
    embed.add_field(
        name=f"現在の候補（{len(candidates)}件）",
        value=cand_text,
        inline=False,
    )
    embed.set_footer(
        text="候補を削除するには「管理」から削除したい候補を選んでくれよな！拓也！"
    )
    return embed


def build_roulette_public_view(roulette_id: int, *, is_open: bool) -> discord.ui.View:
    """公開メッセージに付与する永続ボタン View（custom_id ベース）。"""
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="候補追加",
            emoji="➕",
            style=discord.ButtonStyle.primary,
            custom_id=f"roulette:add:{roulette_id}",
            disabled=not is_open,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="全候補一覧",
            emoji="📋",
            style=discord.ButtonStyle.secondary,
            custom_id=f"roulette:list:{roulette_id}",
        )
    )
    view.add_item(
        discord.ui.Button(
            label="管理",
            emoji="⚙️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"roulette:manage:{roulette_id}",
        )
    )
    return view


def build_export_file(
    roulette: RouletteRecord,
    all_candidates: list[RouletteCandidateRecord],
    winner: RouletteCandidateRecord | list[RouletteCandidateRecord],
    mode_name: str,
    elimination_log: list[str] | None = None,
) -> discord.File:
    """候補一覧と選抜結果をテキストファイルとしてエクスポートする。"""
    winners = [winner] if isinstance(winner, RouletteCandidateRecord) else list(winner)
    lines = [
        f"=== ルーレット #{roulette.id} 結果 ===",
        f"方式: {mode_name}",
        f"オーナーID: {roulette.owner_id}",
    ]
    if len(winners) == 1:
        lines.append(f"当選候補: {winners[0].text} (追加者ID: {winners[0].user_id})")
    else:
        lines.append(f"当選候補 ({len(winners)}件):")
        for idx, w in enumerate(winners, start=1):
            lines.append(f"  {idx}. {w.text} (追加者ID: {w.user_id})")
    lines.extend(
        [
            "",
            f"--- 全候補一覧 ({len(all_candidates)}件) ---",
        ]
    )
    for idx, c in enumerate(all_candidates, start=1):
        lines.append(f"{idx}. {c.text} (追加者ID: {c.user_id})")
    if elimination_log:
        lines.append("")
        lines.append("--- 脱落ログ ---")
        lines.extend(elimination_log)
    data = "\n".join(lines).encode("utf-8")
    return discord.File(io.BytesIO(data), filename=f"roulette_{roulette.id}_result.txt")


class RouletteCreateModal(discord.ui.Modal, title="ルーレット開設設定"):
    """ルーレットの設定を入力するモーダル。"""

    title_input: discord.ui.TextInput = discord.ui.TextInput(
        label="ルーレット名（必須）",
        placeholder="○○のサブ垢名前決めルーレット",
        required=True,
        max_length=50,
    )
    max_per_user_input: discord.ui.TextInput = discord.ui.TextInput(
        label="一人当たりの追加可能数（1〜10個・必須）",
        placeholder="2とか5とか",
        required=True,
        max_length=2,
    )
    max_length_input: discord.ui.TextInput = discord.ui.TextInput(
        label="文字数制限（1〜50文字・必須）",
        placeholder="20とか30とか",
        required=True,
        max_length=2,
    )
    duration_input: discord.ui.TextInput = discord.ui.TextInput(
        label="時間制限（1分〜1週間・必須）",
        placeholder="10m, 1h, 2d, 1w, または分数(60)",
        required=True,
        max_length=20,
    )
    description_input: discord.ui.TextInput = discord.ui.TextInput(
        label="メッセージ（任意）",
        placeholder="候補いっぱいいっぱい裕次郎",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=300,
    )

    def __init__(self, cog: RouletteCog) -> None:
        super().__init__(timeout=300)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        try:
            max_per_user = int(self.max_per_user_input.value.strip())
            max_length = int(self.max_length_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                "追加可能数と文字数制限は整数で入力してホスィ...", ephemeral=True
            )
            return

        if not (1 <= max_per_user <= 10):
            await interaction.response.send_message(
                "一人当たりの追加可能数は 1〜10 の範囲で指定してくれよな～頼むよ～", ephemeral=True
            )
            return
        if not (1 <= max_length <= 50):
            await interaction.response.send_message(
                "文字数制限は 1〜50 の範囲で指定してホスィ...", ephemeral=True
            )
            return

        minutes = parse_duration_minutes(self.duration_input.value)
        if minutes is None:
            await interaction.response.send_message(
                "時間制限は 1分〜1週間 の範囲で指定してホスィ...（例: `10m`, `1h`, `2d`, `1w`, `60`）。",
                ephemeral=True,
            )
            return

        title = self.title_input.value.strip()
        if not title:
            await interaction.response.send_message(
                "ルーレット名を入力してくれよな～頼むよ～", ephemeral=True
            )
            return

        description = self.description_input.value.strip()
        view = RoulettePublishConfirmView(
            self.cog,
            owner_id=interaction.user.id,
            title=title,
            max_per_user=max_per_user,
            max_length=max_length,
            minutes=minutes,
            description=description,
        )
        embed = discord.Embed(
            title=f"🎰 {title}（プレビュー）",
            description=description or "（メッセージなし）",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="1人あたり上限", value=f"{max_per_user}個", inline=True)
        embed.add_field(name="文字数上限", value=f"{max_length}文字", inline=True)
        embed.add_field(name="時間制限", value=f"{minutes}分", inline=True)
        await interaction.response.send_message(
            content="内容を確認して「完了（公開）」ボタンを押すとチャンネルに投稿されるゾ！グッドラック！",
            embed=embed,
            view=view,
            ephemeral=True,
        )



def _resolve_guild_member(guild: discord.Guild | None, user: discord.abc.User) -> discord.Member | None:
    if isinstance(user, discord.Member):
        return user
    if guild is not None:
        return guild.get_member(user.id)
    return None


def _user_can_view_channel(
    guild: discord.Guild | None,
    channel_id: int,
    user: discord.abc.User,
    *,
    resolved_channel: Any = None,
) -> bool:
    if guild is None:
        return False
    member = _resolve_guild_member(guild, user)
    if member is None:
        return False
    ch = resolved_channel
    if ch is None:
        ch = guild.get_channel_or_thread(channel_id) if hasattr(guild, "get_channel_or_thread") else guild.get_channel(channel_id)
    if ch is None or not hasattr(ch, "permissions_for"):
        return False
    perms = ch.permissions_for(member)
    if not isinstance(perms, discord.Permissions):
        return False
    return bool(perms.view_channel)


def _user_can_send_in_channel(
    channel: Any, user: discord.abc.User
) -> bool:
    if channel is None or not hasattr(channel, "permissions_for"):
        return False
    guild = getattr(channel, "guild", None)
    member = _resolve_guild_member(guild, user)
    if member is None:
        return False
    perms = channel.permissions_for(member)
    if not isinstance(perms, discord.Permissions):
        return False
    if not perms.view_channel:
        return False
    if isinstance(channel, discord.Thread):
        if getattr(channel, "locked", False) and not perms.manage_threads:
            return False
        return bool(perms.send_messages_in_threads)
    return bool(perms.send_messages)


class RoulettePublishConfirmView(discord.ui.View):
    """設定完了・公開ボタン View。"""

    def __init__(
        self,
        cog: RouletteCog,
        *,
        owner_id: int,
        title: str,
        max_per_user: int,
        max_length: int,
        minutes: int,
        description: str,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.owner_id = owner_id
        self.title = title
        self.max_per_user = max_per_user
        self.max_length = max_length
        self.minutes = minutes
        self.description = description
        self._published = False

    @discord.ui.button(label="完了（公開）", emoji="✅", style=discord.ButtonStyle.success)
    async def publish_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.guild is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild.id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "この操作はルーレット作成者のみ実行できるゾ。", ephemeral=True
            )
            return
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでだけ利用できるからね。そして天は鳴き、大地は震えるだろうね", ephemeral=True
            )
            return
        if not _user_can_send_in_channel(interaction.channel, interaction.user):
            await interaction.response.send_message(
                "このチャンネルにメッセージを送信する権限がないため、ルーレットを公開できないゾ。",
                ephemeral=True,
            )
            return
        if self._published:
            await interaction.response.defer()
            return
        self._published = True
        self.stop()

        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            return

        deadline_ts = int(time.time()) + self.minutes * 60
        roulette = self.cog.bot.storage.create_roulette(
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            owner_id=self.owner_id,
            title=self.title,
            max_per_user=self.max_per_user,
            max_length=self.max_length,
            deadline_ts=deadline_ts,
            description=self.description,
        )
        embed = build_roulette_embed(roulette, [])
        view = build_roulette_public_view(roulette.id, is_open=True)
        try:
            msg = await interaction.channel.send(embed=embed, view=view)
        except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            self.cog.bot.storage.delete_roulette(roulette.id)
            try:
                await interaction.edit_original_response(
                    content="チャンネルへの投稿に失敗したため、ルーレット作成を取り消したゾ。",
                    embed=None,
                    view=None,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
                pass
            return
        finally:
            view.stop()

        self.cog.bot.storage.set_roulette_message_id(roulette.id, msg.id)
        try:
            await interaction.edit_original_response(
                content=f"ルーレット #{roulette.id} を公開しました！",
                embed=None,
                view=None,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
            pass


class RouletteAddCandidateModal(discord.ui.Modal, title="ルーレット候補を追加"):
    """ルーレット候補を入力するモーダル。"""

    candidate_input: discord.ui.TextInput = discord.ui.TextInput(
        label="候補テキスト",
        placeholder="追加したい候補を入力",
        required=True,
        max_length=50,
    )

    def __init__(self, cog: RouletteCog, roulette_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.roulette_id = roulette_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
            return

        text = self.candidate_input.value.strip()
        if not text:
            try:
                await interaction.edit_original_response(content="空の候補は追加できないゾ")
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
                pass
            return

        async with self.cog._get_roulette_lock(self.roulette_id):
            roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
            if roulette is None or roulette.status != "open" or int(time.time()) >= roulette.deadline_ts:
                try:
                    await interaction.edit_original_response(
                        content="このルーレットはすでに終了または閉鎖されているゾ。間に合わなかっ...たぁ！"
                    )
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
                    pass
                return
            resolved_ch = (
                interaction.channel
                if interaction.channel is not None
                and getattr(interaction.channel, "id", None) == roulette.channel_id
                else None
            )
            if resolved_ch is None and interaction.guild is not None:
                resolved_ch = (
                    interaction.guild.get_channel_or_thread(roulette.channel_id)
                    if hasattr(interaction.guild, "get_channel_or_thread")
                    else interaction.guild.get_channel(roulette.channel_id)
                )
            if resolved_ch is None:
                resolved_ch = await self.cog._resolve_channel(roulette.channel_id)
            if not _user_can_view_channel(
                interaction.guild,
                roulette.channel_id,
                interaction.user,
                resolved_channel=resolved_ch,
            ):
                try:
                    await interaction.edit_original_response(
                        content="このルーレットのチャンネルを閲覧する権限がないため候補を追加できないゾ。"
                    )
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
                    pass
                return
            if len(text) > roulette.max_length:
                try:
                    await interaction.edit_original_response(
                        content=f"文字数上限（{roulette.max_length}文字）を超えてるゾ（現在 {len(text)}文字）"
                    )
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
                    pass
                return

            user_cands = self.cog.bot.storage.list_roulette_candidates(
                roulette.id, user_id=interaction.user.id
            )
            if len(user_cands) >= roulette.max_per_user:
                try:
                    await interaction.edit_original_response(
                        content=f"1人あたりの追加上限（{roulette.max_per_user}個）に達しちゃっ...たぁ！"
                    )
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
                    pass
                return

            self.cog.bot.storage.add_roulette_candidate(
                roulette.id, interaction.user.id, text
            )

        await self.cog.refresh_roulette_message(self.roulette_id)
        try:
            await interaction.edit_original_response(content=f"候補「**{text}**」を追加したゾ")
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
            pass


class RouletteSelectToAddView(discord.ui.View):
    """コマンド経由で候補を追加するルーレットを選ぶ View。"""

    def __init__(self, cog: RouletteCog, roulettes: list[RouletteRecord]) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        options = [
            discord.SelectOption(
                label=(r.title or f"ルーレット #{r.id}")[:80],
                description=f"上限:{r.max_per_user}個 / {r.max_length}文字",
                value=str(r.id),
            )
            for r in roulettes[:25]
        ]
        select = discord.ui.Select(
            placeholder="候補を追加するルーレットを選択",
            options=options,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        values = interaction.data.get("values", []) if interaction.data else []
        if not values:
            await interaction.response.defer()
            return
        try:
            roulette_id = int(values[0])
        except (ValueError, TypeError):
            await interaction.response.defer()
            return
        await interaction.response.send_modal(
            RouletteAddCandidateModal(self.cog, roulette_id)
        )


class RouletteEntryView(discord.ui.View):
    """/roulette コマンド実行時の最初の2択メニュー。"""

    def __init__(self, cog: RouletteCog, guild_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, self.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="ルーレット開設", emoji="🎰", style=discord.ButtonStyle.primary)
    async def open_roulette(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(RouletteCreateModal(self.cog))

    @discord.ui.button(label="候補追加", emoji="➕", style=discord.ButtonStyle.secondary)
    async def add_candidate(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            return
        now_ts = int(time.time())
        open_roulettes = [
            r
            for r in self.cog.bot.storage.list_roulettes_by_guild(
                self.guild_id, status="open"
            )
            if r.deadline_ts > now_ts
        ]
        roulettes: list[RouletteRecord] = []
        for r in open_roulettes:
            resolved_ch = (
                interaction.channel
                if interaction.channel is not None
                and getattr(interaction.channel, "id", None) == r.channel_id
                else None
            )
            if resolved_ch is None and interaction.guild is not None:
                resolved_ch = (
                    interaction.guild.get_channel_or_thread(r.channel_id)
                    if hasattr(interaction.guild, "get_channel_or_thread")
                    else interaction.guild.get_channel(r.channel_id)
                )
            if resolved_ch is None:
                resolved_ch = await self.cog._resolve_channel(r.channel_id)
            if _user_can_view_channel(
                interaction.guild, r.channel_id, interaction.user, resolved_channel=resolved_ch
            ):
                roulettes.append(r)
        if not roulettes:
            try:
                await interaction.followup.send(
                    "現在募集中のルーレットがないゾ", ephemeral=True
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            return
        select_view = RouletteSelectToAddView(self.cog, roulettes)
        try:
            await interaction.followup.send(
                "候補を追加するルーレット入れてホ",
                view=select_view,
                ephemeral=True,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            select_view.stop()


class RouletteManageView(discord.ui.View):
    """ルーレット管理パネル（オーナー/管理者は全操作、非オーナーは自分の候補削除のみ）。"""

    PAGE_SIZE: int = 25

    def __init__(
        self,
        cog: RouletteCog,
        roulette: RouletteRecord,
        candidates: list[RouletteCandidateRecord],
        *,
        is_privileged: bool,
        page: int = 0,
    ) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.roulette_id = roulette.id
        self.is_privileged = is_privileged
        self.candidates = list(candidates)
        total_pages = max(1, (len(self.candidates) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = max(0, min(page, total_pages - 1))
        self._rebuild_items()

    def _total_pages(self) -> int:
        return max(1, (len(self.candidates) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

    def _rebuild_items(self) -> None:
        self.clear_items()
        total_pages = self._total_pages()
        self.page = max(0, min(self.page, total_pages - 1))
        start_idx = self.page * self.PAGE_SIZE
        page_cands = self.candidates[start_idx : start_idx + self.PAGE_SIZE]

        if page_cands:
            options = [
                discord.SelectOption(
                    label=f"#{c.id}: {c.text[:70]}",
                    description=f"追加者ID: {c.user_id}",
                    value=str(c.id),
                )
                for c in page_cands
            ]
            placeholder = (
                f"削除する候補を選択（{self.page + 1}/{total_pages}ページ・全{len(self.candidates)}件）"
                if total_pages > 1
                else "削除する候補を選択"
            )
            select = discord.ui.Select(
                placeholder=placeholder,
                options=options,
                row=0,
            )
            select.callback = self._on_delete_candidate
            self.add_item(select)

        if total_pages > 1:
            prev_btn = discord.ui.Button(
                label="前へ",
                emoji="◀️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page <= 0),
                row=1,
            )
            prev_btn.callback = self._on_prev_page
            self.add_item(prev_btn)

            next_btn = discord.ui.Button(
                label="次へ",
                emoji="▶️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page >= total_pages - 1),
                row=1,
            )
            next_btn.callback = self._on_next_page
            self.add_item(next_btn)

        if self.is_privileged:
            action_row = 2 if total_pages > 1 else 1
            start_btn = discord.ui.Button(
                label="ルーレット開始",
                emoji="🎲",
                style=discord.ButtonStyle.success,
                row=action_row,
            )
            start_btn.callback = self._on_start
            self.add_item(start_btn)

            close_btn = discord.ui.Button(
                label="ルーレット閉鎖・削除",
                emoji="🗑️",
                style=discord.ButtonStyle.danger,
                row=action_row,
            )
            close_btn.callback = self._on_close
            self.add_item(close_btn)

    async def _on_prev_page(self, interaction: discord.Interaction) -> None:
        if self.page > 0:
            self.page -= 1
            self._rebuild_items()
        try:
            await interaction.response.edit_message(view=self)
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    async def _on_next_page(self, interaction: discord.Interaction) -> None:
        if self.page < self._total_pages() - 1:
            self.page += 1
            self._rebuild_items()
        try:
            await interaction.response.edit_message(view=self)
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    def _is_owner_or_admin(
        self, interaction: discord.Interaction, roulette: RouletteRecord
    ) -> bool:
        if interaction.user.id == roulette.owner_id:
            return True
        if interaction.guild is not None and can_manage_bot(
            interaction.user, self.cog.bot.storage, interaction.guild.id
        ):
            return True
        return False

    async def _on_delete_candidate(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            return

        values = interaction.data.get("values", []) if interaction.data else []
        if not values:
            return
        try:
            cand_id = int(values[0])
        except (ValueError, TypeError):
            return

        async with self.cog._get_roulette_lock(self.roulette_id):
            roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
            if roulette is None:
                self.stop()
                try:
                    await interaction.edit_original_response(
                        content="ルーレットが見つからないゾ。", view=None
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            if roulette.status != "open" or int(time.time()) >= roulette.deadline_ts:
                self.stop()
                try:
                    await interaction.edit_original_response(
                        content="募集終了後または選抜中のため候補を削除できないゾ。", view=None
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            candidates = self.cog.bot.storage.list_roulette_candidates(self.roulette_id)
            target_cand = next((c for c in candidates if c.id == cand_id), None)
            if target_cand is None:
                self.stop()
                try:
                    await interaction.edit_original_response(
                        content="指定された候補は見つからないゾ。", view=None
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            if (
                target_cand.user_id != interaction.user.id
                and not self._is_owner_or_admin(interaction, roulette)
            ):
                try:
                    await interaction.followup.send(
                        "他のユーザーの候補は削除できないゾ。", ephemeral=True
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            self.cog.bot.storage.delete_roulette_candidate(cand_id)
        self.stop()
        await self.cog.refresh_roulette_message(self.roulette_id)
        try:
            await interaction.edit_original_response(
                content=f"候補 #{cand_id} を削除したゾ",
                view=None,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    async def _on_start(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
        if roulette is None or not self._is_owner_or_admin(interaction, roulette):
            await interaction.response.send_message(
                "ルーレットの開始はオーナーまたは管理者のみ実行できるゾ。", ephemeral=True
            )
            return
        await self.cog.prompt_start_mode(interaction, self.roulette_id)

    async def _on_close(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
        if roulette is None or not self._is_owner_or_admin(interaction, roulette):
            await interaction.response.send_message(
                "ルーレットの閉鎖・削除はオーナーまたは管理者のみ実行できるゾ。",
                ephemeral=True,
            )
            return
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            return
        self.stop()
        await self.cog.close_and_delete_roulette(self.roulette_id)
        try:
            await interaction.edit_original_response(
                content=f"ルーレット #{self.roulette_id} を閉鎖・削除したゾ",
                view=None,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass


class RouletteExportView(discord.ui.View):
    """結果 Embed に付与し、ボタン押下でテキストエクスポートを送信する View。"""

    def __init__(
        self,
        roulette: RouletteRecord,
        all_candidates: list[RouletteCandidateRecord],
        winner: RouletteCandidateRecord | list[RouletteCandidateRecord],
        mode_name: str,
        elimination_log: list[str] | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.roulette = roulette
        self.all_candidates = all_candidates
        self.winner = winner
        self.mode_name = mode_name
        self.elimination_log = elimination_log

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        storage = getattr(interaction.client, "storage", None)
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="結果をエクスポート", emoji="📄", style=discord.ButtonStyle.secondary
    )
    async def export_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        export_file = build_export_file(
            self.roulette,
            self.all_candidates,
            self.winner,
            self.mode_name,
            self.elimination_log,
        )
        await interaction.response.send_message(file=export_file, ephemeral=True)


class RouletteModeSelectView(discord.ui.View):
    """最終的に残す数（1〜5個）と「一発選抜」「脱落選抜」を選ぶ View。"""

    def __init__(self, cog: RouletteCog, roulette_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.roulette_id = roulette_id
        self.lock = asyncio.Lock()
        self._chosen = False
        self.winner_count: int = 1
        self._winner_select = discord.ui.Select(
            placeholder="最終的に残す数を選択（1〜5個）",
            options=self._build_winner_count_options(),
            row=0,
        )
        self._winner_select.callback = self._on_winner_count_select
        self.add_item(self._winner_select)

    def _build_winner_count_options(self) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=f"最終的に {i}個 残す",
                value=str(i),
                default=(i == self.winner_count),
            )
            for i in range(1, 6)
        ]

    async def _on_winner_count_select(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        values = interaction.data.get("values", []) if interaction.data else []
        if not values:
            await interaction.response.defer()
            return
        try:
            count = int(values[0])
        except (ValueError, TypeError):
            await interaction.response.defer()
            return
        if not (1 <= count <= 5):
            await interaction.response.defer()
            return
        self.winner_count = count
        self._winner_select.options = self._build_winner_count_options()
        try:
            await interaction.response.edit_message(view=self)
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="一発選抜", emoji="🎯", style=discord.ButtonStyle.primary, row=1)
    async def one_shot(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        async with self.lock:
            if self._chosen:
                await interaction.response.defer()
                return
            roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
            if roulette is None:
                self._chosen = True
                self.stop()
                try:
                    await interaction.response.edit_message(
                        content="ルーレットが見つからないゾ。ジャッ！キー！チェン！ジャッ！キー！チェン！",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            is_admin = interaction.guild is not None and can_manage_bot(
                interaction.user, self.cog.bot.storage, interaction.guild.id
            )
            if interaction.user.id != roulette.owner_id and not is_admin:
                try:
                    await interaction.response.send_message(
                        "ルーレットの実行はオーナーまたは管理者のみ行えるゾ。",
                        ephemeral=True,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

            self._chosen = True
            self.stop()
            try:
                await interaction.response.defer()
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                return

        async with self.cog._get_roulette_lock(self.roulette_id):
            fresh_roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
            if fresh_roulette is None:
                try:
                    await interaction.edit_original_response(
                        content="このルーレットはすでに開始・終了または削除されているゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            roulette = fresh_roulette
            rollback_status = (
                "waiting_start"
                if roulette.status == "open" and int(time.time()) >= roulette.deadline_ts
                else roulette.status
            )
            claimed = self.cog.bot.storage.try_claim_roulette_status(
                self.roulette_id, ("open", "waiting_start"), "closed"
            )
            if not claimed:
                try:
                    await interaction.edit_original_response(
                        content="このルーレットはすでに開始・終了または削除されているゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

            candidates = self.cog.bot.storage.list_roulette_candidates(
                self.roulette_id
            )
            if not candidates:
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content="候補が0件のため選抜できません。 う、羽毛…", view=None
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

            if len(candidates) < self.winner_count:
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content=f"候補が {len(candidates)} 件しかないため、{self.winner_count} 個を選抜できません。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

            winners = random.sample(candidates, self.winner_count)
            if len(winners) == 1:
                result_desc = f"選ばれたのは… **{winners[0].text}** (<@{winners[0].user_id}>) です！"
                mode_name = "一発選抜"
            else:
                winner_lines = "\n".join(
                    f"`{i}.` **{w.text}** (<@{w.user_id}>)"
                    for i, w in enumerate(winners, start=1)
                )
                result_desc = f"選ばれたのは以下の **{len(winners)}件** です！\n{winner_lines}"
                mode_name = f"一発選抜（{len(winners)}個）"
            embed = discord.Embed(
                title=f"🎉 ルーレット #{roulette.id} 結果",
                description=result_desc,
                color=discord.Color.gold(),
            )
            export_view = RouletteExportView(roulette, candidates, winners, mode_name)
            channel = await self.cog._resolve_channel(roulette.channel_id)
            if not isinstance(channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES):
                export_view.stop()
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content="結果の送信先チャンネルが見つからないため選抜を中断したゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            if not is_admin and not _user_can_send_in_channel(channel, interaction.user):
                export_view.stop()
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content="対象チャンネルへのメッセージ送信権限がないため選抜を実行できないゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            try:
                await asyncio.wait_for(channel.send(embed=embed, view=export_view), timeout=15.0)
            except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                export_view.stop()
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content="結果メッセージの送信に失敗したため選抜を取り消したゾ。もう一度試してくれよな～",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

        await self.cog.close_and_delete_roulette(roulette.id)
        try:
            await interaction.edit_original_response(
                content="ルーレット終わり！閉廷！", view=None
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    @discord.ui.button(label="脱落選抜", emoji="🔥", style=discord.ButtonStyle.danger, row=1)
    async def elimination(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        _resp_errs = (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError)
        async with self.lock:
            if self._chosen:
                try:
                    await interaction.response.defer()
                except _resp_errs:
                    pass
                return
            roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
            if roulette is None:
                self._chosen = True
                self.stop()
                try:
                    await interaction.response.edit_message(
                        content="ルーレットが見つからないゾ。ジャッ！キー！チェン！ジャッ！キー！チェン！",
                        view=None,
                    )
                except _resp_errs:
                    pass
                return
            is_admin = interaction.guild is not None and can_manage_bot(
                interaction.user, self.cog.bot.storage, interaction.guild.id
            )
            if interaction.user.id != roulette.owner_id and not is_admin:
                try:
                    await interaction.response.send_message(
                        "ルーレットの実行はオーナーまたは管理者のみ行えるゾ。",
                        ephemeral=True,
                    )
                except _resp_errs:
                    pass
                return
            self._chosen = True
            self.stop()
        count_view = RouletteEliminationCountView(
            self.cog, self.roulette_id, winner_count=self.winner_count
        )
        try:
            await interaction.response.edit_message(
                content=(
                    f"最終的に残す数: **{self.winner_count}個**\n"
                    "1回の続行で脱落させる数（最大5個）を選択してくれよな～頼むよ～オッスお願いしまーす"
                ),
                view=count_view,
            )
        except _resp_errs:
            count_view.stop()


class RouletteEliminationCountView(discord.ui.View):
    """脱落選抜の1回あたり脱落数（1〜5個）を選択する View。"""

    def __init__(
        self, cog: RouletteCog, roulette_id: int, *, winner_count: int = 1
    ) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.roulette_id = roulette_id
        self.winner_count = max(1, min(5, winner_count))
        self.lock = asyncio.Lock()
        self._chosen = False
        options = [
            discord.SelectOption(label=f"{i}個ずつ脱落", value=str(i))
            for i in range(1, 6)
        ]
        select = discord.ui.Select(placeholder="脱落数を選択（1〜5個）", options=options)
        select.callback = self._on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        values = interaction.data.get("values", []) if interaction.data else []
        if not values:
            await interaction.response.defer()
            return
        try:
            step_count = int(values[0])
        except (ValueError, TypeError):
            await interaction.response.defer()
            return
        async with self.lock:
            if self._chosen:
                await interaction.response.defer()
                return
            roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
            if roulette is None:
                self._chosen = True
                self.stop()
                try:
                    await interaction.response.edit_message(
                        content="ルーレットが見つからないゾ。ジャッ！キー！チェン！ジャッ！キー！チェン！",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            is_admin = interaction.guild is not None and can_manage_bot(
                interaction.user, self.cog.bot.storage, interaction.guild.id
            )
            if interaction.user.id != roulette.owner_id and not is_admin:
                try:
                    await interaction.response.send_message(
                        "ルーレットの実行はオーナーまたは管理者のみ行えるゾ。",
                        ephemeral=True,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            self._chosen = True
            self.stop()
            try:
                await interaction.response.defer()
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                return

        async with self.cog._get_roulette_lock(self.roulette_id):
            fresh_roulette = self.cog.bot.storage.get_roulette(self.roulette_id)
            if fresh_roulette is None:
                try:
                    await interaction.edit_original_response(
                        content="このルーレットはすでに開始・終了または削除されているゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            roulette = fresh_roulette
            rollback_status = (
                "waiting_start"
                if roulette.status == "open" and int(time.time()) >= roulette.deadline_ts
                else roulette.status
            )
            claimed = self.cog.bot.storage.try_claim_roulette_status(
                self.roulette_id, ("open", "waiting_start"), "running_elimination"
            )
            if not claimed:
                try:
                    await interaction.edit_original_response(
                        content="このルーレットはすでに開始・終了または削除されているゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

            candidates = self.cog.bot.storage.list_roulette_candidates(
                self.roulette_id
            )
            if len(candidates) <= self.winner_count:
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content=f"脱落選抜で {self.winner_count} 個残すには最低 {self.winner_count + 1} 件の候補が必要です。お兄さん許して～",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

            view = RouletteEliminationStepView(
                self.cog,
                roulette,
                candidates,
                step_count=step_count,
                winner_count=self.winner_count,
            )
            channel = await self.cog._resolve_channel(roulette.channel_id)
            if not isinstance(channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES):
                view.stop()
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content="送信先チャンネルが見つからないため脱落選抜を開始できなかったゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            if not is_admin and not _user_can_send_in_channel(channel, interaction.user):
                view.stop()
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content="対象チャンネルへのメッセージ送信権限がないため脱落選抜を開始できないゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            try:
                sent = await asyncio.wait_for(
                    channel.send(embed=view.build_status_embed(), view=view),
                    timeout=15.0,
                )
                view._message = sent
            except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                view.stop()
                self.cog.bot.storage.set_roulette_status(
                    self.roulette_id, rollback_status
                )
                try:
                    await interaction.edit_original_response(
                        content="チャンネルへのメッセージ送信に失敗したゾ。",
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

        await self.cog.refresh_roulette_message(self.roulette_id)
        start_detail = (
            f"{step_count}個ずつ"
            if self.winner_count == 1
            else f"{step_count}個ずつ・最終{self.winner_count}個残し"
        )
        try:
            await interaction.edit_original_response(
                content=f"脱落選抜（{start_detail}）を開始しました！チャンネルの「続行」ボタンで進めてくれよな～頼むよ～",
                view=None,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass


class RouletteEliminationStepView(discord.ui.View):
    """脱落選抜を「続行」ボタンで進める公開 View。"""

    def __init__(
        self,
        cog: RouletteCog,
        roulette: RouletteRecord,
        candidates: list[RouletteCandidateRecord],
        *,
        step_count: int,
        winner_count: int = 1,
        all_candidates: list[RouletteCandidateRecord] | None = None,
        elimination_log: list[str] | None = None,
        step_lock: asyncio.Lock | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.roulette = roulette
        self.all_candidates = list(all_candidates) if all_candidates is not None else list(candidates)
        self.remaining = list(candidates)
        self.step_count = step_count
        self.winner_count = max(1, min(5, winner_count))
        self.elimination_log: list[str] = list(elimination_log) if elimination_log is not None else []
        self._step_lock = step_lock if step_lock is not None else asyncio.Lock()
        self._message: discord.Message | discord.PartialMessage | None = None
        self._closed: bool = False
        active_views = getattr(cog, "_active_elim_views", None)
        if isinstance(active_views, set):
            active_views.add(self)

    def stop(self) -> None:
        active_views = getattr(self.cog, "_active_elim_views", None)
        if isinstance(active_views, set):
            active_views.discard(self)
        super().stop()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        async with self._step_lock:
            async with self.cog._get_roulette_lock(self.roulette.id):
                if self._closed or len(self.remaining) <= self.winner_count:
                    return
                self._closed = True
                self.stop()
                if self._message is not None:
                    try:
                        await self._message.edit(view=None)
                    except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                        pass
                storage = getattr(getattr(self.cog, "bot", None), "storage", None)
                if storage is not None:
                    current = storage.get_roulette(self.roulette.id)
                    if current is None or current.status != "running_elimination":
                        return
                await self.cog._close_and_delete_roulette_locked(self.roulette.id)
                resolve_fn = getattr(self.cog, "_resolve_channel", None)
                if asyncio.iscoroutinefunction(resolve_fn):
                    channel = await resolve_fn(self.roulette.channel_id)
                    if isinstance(channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES):
                        ref = (
                            self._message
                            if isinstance(self._message, (discord.Message, discord.PartialMessage))
                            else None
                        )
                        await safe_discord_call(
                            lambda: channel.send(
                                content=(
                                    f"⏰ ルーレット #{self.roulette.id} の脱落選抜は操作がないまま時間切れとなったため、"
                                    "中断して閉鎖・削除したゾ。"
                                ),
                                reference=ref,
                                mention_author=False,
                            ),
                            context="roulette.elim_timeout_notify",
                        )

    def build_status_embed(self, latest_eliminated: list[RouletteCandidateRecord] | None = None) -> discord.Embed:
        desc_detail = (
            f"1回あたり最大 {self.step_count}個 脱落"
            if self.winner_count == 1
            else f"最終 **{self.winner_count}個** 残し / 1回あたり最大 {self.step_count}個 脱落"
        )
        embed = discord.Embed(
            title=f"🔥 ルーレット #{self.roulette.id} 脱落選抜中",
            description=f"残り候補: **{len(self.remaining)}件**（{desc_detail}）",
            color=discord.Color.orange(),
        )
        if latest_eliminated:
            elim_text = "\n".join(
                f"{c.text} (<@{c.user_id}>)" for c in latest_eliminated
            )
            if len(elim_text) > 1000:
                elim_text = elim_text[:997] + "..."
            embed.add_field(name="今回の脱落者", value=elim_text, inline=False)

        rem_lines = [
            f"`{i}.` {c.text} (<@{c.user_id}>)"
            for i, c in enumerate(self.remaining, start=1)
        ]
        rem_text = "\n".join(rem_lines)
        if len(self.remaining) > 20 or len(rem_text) > 950:
            short_lines = rem_lines[:15]
            short_lines.append(f"候補に溺れる！溺れる！他にあと {len(self.remaining) - 15} 件")
            rem_text = "\n".join(short_lines)
            if len(rem_text) > 1000:
                rem_text = rem_text[:997] + "..."
        embed.add_field(name="残り候補", value=rem_text or "なし", inline=False)
        return embed

    @discord.ui.button(label="残り候補一覧", emoji="📋", style=discord.ButtonStyle.secondary)
    async def show_remaining(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        lines = [
            f"{i}. {c.text} (<@{c.user_id}>)"
            for i, c in enumerate(self.remaining, start=1)
        ]
        text = "\n".join(lines)
        if len(text) <= 1900:
            await interaction.response.send_message(
                f"**残り候補一覧（{len(self.remaining)}件）**\n{text}",
                ephemeral=True,
            )
        else:
            file = discord.File(
                io.BytesIO(text.encode("utf-8")),
                filename=f"roulette_{self.roulette.id}_remaining.txt",
            )
            await interaction.response.send_message(
                content=f"残り候補一覧（{len(self.remaining)}件）をファイルで送信します。",
                file=file,
                ephemeral=True,
            )

    @discord.ui.button(label="続行", emoji="▶️", style=discord.ButtonStyle.danger)
    async def next_step(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        is_admin = (
            interaction.guild is not None
            and can_manage_bot(interaction.user, self.cog.bot.storage, interaction.guild.id)
        )
        if interaction.user.id != self.roulette.owner_id and not is_admin:
            await interaction.response.send_message(
                "続行ボタンはルーレットオーナーまたは管理者のみ押せます。大会近いからね、しょうがないね(意味不明)",
                ephemeral=True,
            )
            return

        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
            return

        async with self._step_lock:
          async with self.cog._get_roulette_lock(self.roulette.id):
            if (
                self._message is not None
                and interaction.message is not None
                and interaction.message.id != self._message.id
            ):
                return
            if self._message is None and interaction.message is not None:
                self._message = interaction.message
            if self._closed or self.is_finished() or len(self.remaining) <= self.winner_count:
                return
            if not is_admin:
                step_channel = (
                    interaction.channel
                    if interaction.channel is not None
                    and getattr(interaction.channel, "id", None) == self.roulette.channel_id
                    else await self.cog._resolve_channel(self.roulette.channel_id)
                )
                if not _user_can_send_in_channel(step_channel, interaction.user):
                    try:
                        await interaction.followup.send(
                            "対象チャンネルへのメッセージ送信権限がないため脱落選抜を続行できないゾ。",
                            ephemeral=True,
                        )
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
            current_roulette = self.cog.bot.storage.get_roulette(self.roulette.id)
            if current_roulette is None or current_roulette.status != "running_elimination":
                self._closed = True
                self.stop()
                try:
                    await interaction.edit_original_response(view=None)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited):
                    pass
                try:
                    await interaction.followup.send(
                        "このルーレットはすでに閉鎖または削除されているゾ。",
                        ephemeral=True,
                    )
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited):
                    pass
                return

            prev_remaining = list(self.remaining)
            prev_log_len = len(self.elimination_log)
            num_to_elim = min(self.step_count, len(self.remaining) - self.winner_count)
            eliminated = random.sample(self.remaining, num_to_elim)
            elim_ids = {c.id for c in eliminated}
            self.remaining = [c for c in self.remaining if c.id not in elim_ids]
            for c in eliminated:
                self.elimination_log.append(f"脱落: {c.text} (追加者ID: {c.user_id})")

            if len(self.remaining) <= self.winner_count:
                winners = list(self.remaining)
                if len(winners) == 1:
                    result_desc = f"**{winners[0].text}** (<@{winners[0].user_id}>)に決まったゾ。たまげたなあ"
                    mode_name = f"脱落選抜（{self.step_count}個ずつ）"
                else:
                    winner_lines = "\n".join(
                        f"`{i}.` **{w.text}** (<@{w.user_id}>)"
                        for i, w in enumerate(winners, start=1)
                    )
                    result_desc = f"以下の **{len(winners)}件** に決まったゾ。たまげたなあ\n{winner_lines}"
                    mode_name = f"脱落選抜（{self.step_count}個ずつ・最終{self.winner_count}個）"
                embed = discord.Embed(
                    title=f"ルーレット #{self.roulette.id} 結果",
                    description=result_desc,
                    color=discord.Color.gold(),
                )
                export_view = RouletteExportView(
                    self.roulette,
                    self.all_candidates,
                    winners,
                    mode_name,
                    self.elimination_log,
                )
                try:
                    await asyncio.wait_for(
                        interaction.followup.send(embed=embed, view=export_view),
                        timeout=15.0,
                    )
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    export_view.stop()
                    self.remaining = prev_remaining
                    del self.elimination_log[prev_log_len:]
                    try:
                        await interaction.followup.send(
                            "結果メッセージの送信に失敗したため、このステップを取り消したゾ。もう一度「続行」を押してくれよな～",
                            ephemeral=True,
                        )
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                try:
                    await asyncio.wait_for(interaction.edit_original_response(view=None), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    if self._message is not None:
                        try:
                            await asyncio.wait_for(self._message.edit(view=None), timeout=15.0)
                        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            pass
                self._closed = True
                self.stop()
                await self.cog._close_and_delete_roulette_locked(self.roulette.id)
            else:
                next_view = RouletteEliminationStepView(
                    self.cog,
                    self.roulette,
                    self.remaining,
                    step_count=self.step_count,
                    winner_count=self.winner_count,
                    all_candidates=self.all_candidates,
                    elimination_log=self.elimination_log,
                    step_lock=self._step_lock,
                )
                status_embed = next_view.build_status_embed(eliminated)
                channel = await self.cog._resolve_channel(self.roulette.channel_id)
                messageable_channel = (
                    channel
                    if isinstance(channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES)
                    else (
                        interaction.channel
                        if isinstance(interaction.channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES)
                        else None
                    )
                )
                new_msg: discord.Message | discord.PartialMessage | None = None
                try:
                    if messageable_channel is not None:
                        try:
                            new_msg = await asyncio.wait_for(
                                messageable_channel.send(
                                    embed=status_embed,
                                    view=next_view,
                                ),
                                timeout=15.0,
                            )
                        except discord.Forbidden:
                            sent_wh = await asyncio.wait_for(
                                interaction.followup.send(
                                    embed=status_embed,
                                    view=next_view,
                                    wait=True,
                                ),
                                timeout=15.0,
                            )
                            new_msg = messageable_channel.get_partial_message(sent_wh.id)
                    else:
                        sent_wh = await asyncio.wait_for(
                            interaction.followup.send(
                                embed=status_embed,
                                view=next_view,
                                wait=True,
                            ),
                            timeout=15.0,
                        )
                        new_msg = sent_wh
                except (discord.NotFound, discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    # 新規メッセージ送信に失敗した場合は状態を戻し、旧メッセージのボタンを残して再試行可能にする
                    next_view._closed = True
                    next_view.stop()
                    self.remaining = prev_remaining
                    del self.elimination_log[prev_log_len:]
                    try:
                        await interaction.followup.send(
                            "メッセージの送信に失敗したため、このステップを取り消したゾ。もう一度「続行」を押してくれよな～",
                            ephemeral=True,
                        )
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                next_view._message = new_msg
                self._closed = True
                self.stop()
                try:
                    await asyncio.wait_for(interaction.edit_original_response(view=None), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    if self._message is not None:
                        try:
                            await asyncio.wait_for(self._message.edit(view=None), timeout=15.0)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            pass


class RouletteAdminSelectView(discord.ui.View):
    """管理者用：全ルーレットから管理対象を選択する View。"""

    def __init__(self, cog: RouletteCog, roulettes: list[RouletteRecord]) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        options = [
            discord.SelectOption(
                label=(r.title or f"ルーレット #{r.id}")[:80],
                description=f"状態: {r.status} / オーナーID: {r.owner_id}",
                value=str(r.id),
            )
            for r in roulettes[:25]
        ]
        select = discord.ui.Select(placeholder="管理するルーレットを選択", options=options)
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        _resp_errs = (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError)
        if interaction.guild is None or not can_manage_bot(
            interaction.user, self.cog.bot.storage, interaction.guild.id
        ):
            try:
                await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            except _resp_errs:
                pass
            return
        values = interaction.data.get("values", []) if interaction.data else []
        if not values:
            try:
                await interaction.response.defer()
            except _resp_errs:
                pass
            return
        try:
            roulette_id = int(values[0])
        except (ValueError, TypeError):
            try:
                await interaction.response.defer()
            except _resp_errs:
                pass
            return
        roulette = self.cog.bot.storage.get_roulette(roulette_id)
        if roulette is None:
            try:
                await interaction.response.edit_message(
                    content="ルーレットが見つかりません。", view=None
                )
            except _resp_errs:
                pass
            return
        candidates = self.cog.bot.storage.list_roulette_candidates(roulette_id)
        view = RouletteManageView(self.cog, roulette, candidates, is_privileged=True)
        try:
            await interaction.response.edit_message(
                content=f"【管理者モード】ルーレット #{roulette.id} の管理パネル",
                view=view,
            )
        except _resp_errs:
            view.stop()


class RouletteCog(commands.Cog):
    """ルーレット機能を提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self._roulette_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._active_elim_views: set[RouletteEliminationStepView] = set()

    def _get_roulette_lock(self, roulette_id: int) -> asyncio.Lock:
        lock = self._roulette_locks.get(roulette_id)
        if lock is None:
            lock = asyncio.Lock()
            self._roulette_locks[roulette_id] = lock
        return lock

    async def _resolve_channel(self, channel_id: int) -> discord.abc.GuildChannel | discord.Thread | None:
        channel = self.bot.get_channel(channel_id)
        if channel is not None:
            return channel  # type: ignore[return-value]
        fetched = await safe_discord_call(
            lambda: self.bot.fetch_channel(channel_id),
            context="roulette.fetch_channel",
        )
        return fetched  # type: ignore[return-value]

    async def cog_load(self) -> None:
        recovered = self.bot.storage.reset_running_elimination_roulettes()
        if recovered:
            logger.info(
                "再起動前に脱落選抜中だったルーレット %d 件を開始待ち状態へ復旧しました。",
                recovered,
            )
        if not self._deadline_watcher.is_running():
            self._deadline_watcher.start()

    async def cog_unload(self) -> None:
        if self._deadline_watcher.is_running():
            self._deadline_watcher.cancel()
        for view in list(self._active_elim_views):
            view._closed = True
            view.stop()
        self._active_elim_views.clear()

    async def refresh_roulette_message(self, roulette_id: int) -> None:
        async with self._get_roulette_lock(roulette_id):
            await self._refresh_roulette_message_locked(roulette_id)

    async def _refresh_roulette_message_locked(self, roulette_id: int) -> None:
        roulette = self.bot.storage.get_roulette(roulette_id)
        if roulette is None or roulette.message_id == 0:
            return
        channel = await self._resolve_channel(roulette.channel_id)
        if not isinstance(channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES):
            return
        candidates = self.bot.storage.list_roulette_candidates(roulette_id)
        partial_msg = channel.get_partial_message(roulette.message_id)
        pub_view = build_roulette_public_view(
            roulette.id, is_open=(roulette.status == "open")
        )
        try:
            await safe_discord_call(
                lambda: partial_msg.edit(
                    embed=build_roulette_embed(roulette, candidates),
                    view=pub_view,
                ),
                context="roulette.refresh_edit",
            )
        finally:
            pub_view.stop()

    async def close_and_delete_roulette(self, roulette_id: int) -> None:
        async with self._get_roulette_lock(roulette_id):
            await self._close_and_delete_roulette_locked(roulette_id)

    async def _close_and_delete_roulette_locked(self, roulette_id: int) -> None:
            for elim_view in list(self._active_elim_views):
                if elim_view.roulette.id != roulette_id:
                    continue
                elim_view._closed = True
                elim_view.stop()
                elim_msg = getattr(elim_view, "_message", None)
                if elim_msg is not None:
                    try:
                        await asyncio.wait_for(elim_msg.edit(view=None), timeout=15.0)
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                        discord.RateLimited,
                        aiohttp.ClientError,
                        TimeoutError,
                    ):
                        pass
            roulette = self.bot.storage.get_roulette(roulette_id)
            if roulette is not None and roulette.message_id != 0:
                channel = await self._resolve_channel(roulette.channel_id)
                if isinstance(channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES):
                    candidates = self.bot.storage.list_roulette_candidates(roulette_id)
                    closed_roulette = RouletteRecord(
                        id=roulette.id,
                        guild_id=roulette.guild_id,
                        channel_id=roulette.channel_id,
                        message_id=roulette.message_id,
                        owner_id=roulette.owner_id,
                        title=roulette.title,
                        max_per_user=roulette.max_per_user,
                        max_length=roulette.max_length,
                        deadline_ts=roulette.deadline_ts,
                        description=roulette.description,
                        status="closed",
                    )
                    try:
                        msg = await asyncio.wait_for(channel.fetch_message(roulette.message_id), timeout=15.0)
                        await asyncio.wait_for(
                            msg.edit(
                                embed=build_roulette_embed(closed_roulette, candidates),
                                view=None,
                            ),
                            timeout=15.0,
                        )
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                        discord.RateLimited,
                        aiohttp.ClientError,
                        TimeoutError,
                    ):
                        pass
            self.bot.storage.delete_roulette(roulette_id)

    async def prompt_start_mode(
        self, interaction: discord.Interaction, roulette_id: int
    ) -> None:
        candidates = self.bot.storage.list_roulette_candidates(roulette_id)
        if not candidates:
            await interaction.response.send_message(
                "候補が0件のためルーレットを開始できません。", ephemeral=True
            )
            return
        view = RouletteModeSelectView(self, roulette_id)
        prompt_text = "最終的に残す数（1〜5個）と選抜方式を選択してくれよな～頼むよ～"
        if interaction.response.is_done():
            await interaction.followup.send(
                prompt_text, view=view, ephemeral=True
            )
        else:
            await interaction.response.send_message(
                prompt_text, view=view, ephemeral=True
            )

    @tasks.loop(seconds=15)
    async def _deadline_watcher(self) -> None:
        try:
            now_ts = int(time.time())
            expired = self.bot.storage.list_expired_open_roulettes(now_ts)
            for roulette in expired:
                async with self._get_roulette_lock(roulette.id):
                    if not self.bot.storage.try_claim_roulette_status(
                        roulette.id, ("open",), "waiting_start"
                    ):
                        continue
                    await self._refresh_roulette_message_locked(roulette.id)
                    current = self.bot.storage.get_roulette(roulette.id)
                    if current is None or current.status != "waiting_start":
                        continue
                    channel = await self._resolve_channel(current.channel_id)
                    if isinstance(channel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES):
                        view = discord.ui.View(timeout=None)
                        view.add_item(
                            discord.ui.Button(
                                label="ルーレット開始",
                                emoji="🎲",
                                style=discord.ButtonStyle.success,
                                custom_id=f"roulette:start:{current.id}",
                            )
                        )
                        try:
                            await safe_discord_call(
                                lambda: channel.send(
                                    content=f"<@{current.owner_id}> ルーレット #{current.id} の募集時間が終了しました！開始ボタンを押してルーレットを回してくれよな～頼むよ～",
                                    view=view,
                                ),
                                context="roulette.deadline_send",
                                retry_network_errors=False,
                            )
                        finally:
                            view.stop()
        except Exception:
            logger.exception("ルーレット締切監視ループでエラーが発生しました。")

    @_deadline_watcher.before_loop
    async def _before_deadline_watcher(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener("on_interaction")
    async def _handle_roulette_buttons(self, interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id", ""))
        if not custom_id.startswith("roulette:"):
            return
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.bot.storage, interaction.guild_id
        ):
            try:
                await interaction.response.send_message(
                    "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                    ephemeral=True,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            return

        parts = custom_id.split(":")
        if len(parts) != 3:
            return
        _, action, raw_id = parts
        try:
            roulette_id = int(raw_id)
        except ValueError:
            return

        roulette = self.bot.storage.get_roulette(roulette_id)
        _resp_errs = (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError)
        if roulette is None or (
            interaction.guild_id is not None and roulette.guild_id != interaction.guild_id
        ):
            try:
                await interaction.response.send_message(
                    "このルーレットはすでに終了または削除されています。", ephemeral=True
                )
            except _resp_errs:
                pass
            return

        if action == "add":
            if roulette.status != "open" or int(time.time()) >= roulette.deadline_ts:
                try:
                    await interaction.response.send_message(
                        "このルーレットの候補募集は終了しています。", ephemeral=True
                    )
                except _resp_errs:
                    pass
                return
            try:
                await interaction.response.send_modal(
                    RouletteAddCandidateModal(self, roulette_id)
                )
            except _resp_errs:
                pass
        elif action == "list":
            candidates = self.bot.storage.list_roulette_candidates(roulette_id)
            if not candidates:
                try:
                    await interaction.response.send_message(
                        "（まだ候補が）ないです", ephemeral=True
                    )
                except _resp_errs:
                    pass
                return
            lines = [
                f"{i}. {c.text} (<@{c.user_id}>)"
                for i, c in enumerate(candidates, start=1)
            ]
            text = "\n".join(lines)
            try:
                if len(text) <= 1900:
                    await interaction.response.send_message(
                        f"**全候補一覧（{len(candidates)}件）**\n{text}",
                        ephemeral=True,
                    )
                else:
                    file = discord.File(
                        io.BytesIO(text.encode("utf-8")),
                        filename=f"roulette_{roulette.id}_candidates.txt",
                    )
                    await interaction.response.send_message(
                        content=f"全候補一覧（{len(candidates)}件）をファイルで送信します。",
                        file=file,
                        ephemeral=True,
                    )
            except _resp_errs:
                pass
        elif action == "manage":
            is_privileged = interaction.user.id == roulette.owner_id or (
                interaction.guild is not None
                and can_manage_bot(
                    interaction.user, self.bot.storage, interaction.guild.id
                )
            )
            if is_privileged:
                candidates = self.bot.storage.list_roulette_candidates(roulette_id)
                view = RouletteManageView(
                    self, roulette, candidates, is_privileged=True
                )
                try:
                    await interaction.response.send_message(
                        f"ルーレット #{roulette.id} の管理パネル",
                        view=view,
                        ephemeral=True,
                    )
                except _resp_errs:
                    view.stop()
            else:
                own_candidates = self.bot.storage.list_roulette_candidates(
                    roulette_id, user_id=interaction.user.id
                )
                if not own_candidates:
                    try:
                        await interaction.response.send_message(
                            "ホモの兄ちゃんが追加した候補はありません。", ephemeral=True
                        )
                    except _resp_errs:
                        pass
                    return
                view = RouletteManageView(
                    self, roulette, own_candidates, is_privileged=False
                )
                try:
                    await interaction.response.send_message(
                        f"ルーレット #{roulette.id} のあなたの候補管理",
                        view=view,
                        ephemeral=True,
                    )
                except _resp_errs:
                    view.stop()
        elif action == "start":
            is_privileged = interaction.user.id == roulette.owner_id or (
                interaction.guild is not None
                and can_manage_bot(
                    interaction.user, self.bot.storage, interaction.guild.id
                )
            )
            if not is_privileged:
                try:
                    await interaction.response.send_message(
                        "このボタンはルーレットオーナーまたは管理者のみ使用できます。",
                        ephemeral=True,
                    )
                except _resp_errs:
                    pass
                return
            try:
                await self.prompt_start_mode(interaction, roulette_id)
            except _resp_errs:
                pass

    @app_commands.command(
        name="roulette",
        description="ルーレットを開けて候補追加ペロペロ舐めち",
    )
    @app_commands.guild_only()
    async def roulette_cmd(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できます。", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "実行したい操作を選択してくれよな～頼むよ～",
            view=RouletteEntryView(self, interaction.guild.id),
            ephemeral=True,
        )

    @app_commands.command(
        name="admin-roulette",
        description="サーバー内の全ルーレットを管理するゾ。多分管理者専用だと思うんですけど（名推理）",
    )
    @app_commands.guild_only()
    async def roulette_admin_cmd(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できます。", ephemeral=True
            )
            return
        if not can_manage_bot(interaction.user, self.bot.storage, interaction.guild.id):
            await interaction.response.send_message(
                "このコマンドは管理者または許可された管理ロールのみ実行できます。",
                ephemeral=True,
            )
            return
        roulettes = self.bot.storage.list_roulettes_by_guild(interaction.guild.id)
        if not roulettes:
            await interaction.response.send_message(
                "現在このサーバーにアクティブなルーレットはありません。",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "管理するルーレットを選択してくれよな～頼むよ～",
            view=RouletteAdminSelectView(self, roulettes),
            ephemeral=True,
        )


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(RouletteCog(bot))
