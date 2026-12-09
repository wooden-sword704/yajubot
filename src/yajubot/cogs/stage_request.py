"""ステージチャンネル内のスピーカーリクエスト機能を提供する Cog。"""

from __future__ import annotations

import asyncio
import time
import weakref

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.cogs.proxy import can_manage_bot
from yajubot.storage import is_user_allowed_in_guild

HAND_RAISE_COOLDOWN_SECONDS = 30.0

REJECT_TIMEOUT_OPTIONS: tuple[tuple[str, int], ...] = (
    ("5分", 5 * 60),
    ("15分", 15 * 60),
    ("30分", 30 * 60),
    ("1時間", 60 * 60),
    ("6時間", 6 * 60 * 60),
    ("1日", 24 * 60 * 60),
    ("3日", 3 * 24 * 60 * 60),
    ("1週間", 7 * 24 * 60 * 60),
)


def can_moderate_stage(
    member: discord.abc.User, bot: YajuBot, guild_id: int
) -> bool:
    """ステージモデレーターロールまたは Bot 管理権限を持つか判定する。"""
    if can_manage_bot(member, bot.storage, guild_id):
        return True
    if not isinstance(member, discord.Member):
        return False
    settings = bot.storage.get_guild_settings(guild_id)
    if not settings.stage_mod_role_ids:
        return False
    member_role_ids = {r.id for r in member.roles}
    return any(rid in member_role_ids for rid in settings.stage_mod_role_ids)


class StageRejectTimeoutView(discord.ui.View):
    """拒否時に申請タイムアウト（任意）を選択して拒否を確定する View。"""

    def __init__(
        self,
        request_view: StageRequestView,
        request_message: discord.Message | None,
    ) -> None:
        super().__init__(timeout=120)
        self.request_view = request_view
        self.request_message = request_message
        self.selected_seconds: int = 0
        self.selected_label: str | None = None

        options = [
            discord.SelectOption(label=f"{label} タイムアウト", value=str(sec))
            for label, sec in REJECT_TIMEOUT_OPTIONS
        ]
        select = discord.ui.Select(
            placeholder="申請タイムアウトを選択（未選択ならタイムアウトなし）",
            min_values=0,
            max_values=1,
            options=options,
            row=0,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values", []) if interaction.data else []
        if values:
            sec = int(values[0])
            self.selected_seconds = sec
            self.selected_label = next(
                (lbl for lbl, s in REJECT_TIMEOUT_OPTIONS if s == sec), f"{sec}秒"
            )
        else:
            self.selected_seconds = 0
            self.selected_label = None
        await interaction.response.defer()

    @discord.ui.button(
        label="拒否を確定する", emoji="❌", style=discord.ButtonStyle.danger, row=1
    )
    async def confirm_reject(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        rv = self.request_view
        if not is_user_allowed_in_guild(
            interaction.user, rv.bot.storage, rv.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        if not can_moderate_stage(interaction.user, rv.bot, rv.guild_id):
            await interaction.response.send_message(
                "承認・拒否はステージモデレーターまたは管理者のみ実行できるゾ。",
                ephemeral=True,
            )
            return
        try:
            await interaction.response.defer()
        except (
            discord.NotFound,
            discord.HTTPException,
            discord.RateLimited,
            aiohttp.ClientError,
            TimeoutError,
        ):
            return

        reject_state = "ok"
        async with rv._lock:
            if rv.is_finished():
                self.stop()
                reject_state = "finished"
            elif rv._handled:
                reject_state = "busy"
            else:
                rv._handled = True
                rv.stop()
                self.stop()
                rv.cog.clear_pending(rv.guild_id, rv.requester_id, expected_view=rv)

        if reject_state == "finished":
            try:
                await asyncio.wait_for(
                    interaction.edit_original_response(
                        content="このリクエストはすでに対応済みまたは期限切れだゾ。",
                        view=None,
                    ),
                    timeout=15.0,
                )
            except (
                discord.NotFound,
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                pass
            return
        if reject_state == "busy":
            try:
                await asyncio.wait_for(
                    interaction.followup.send(
                        "他のモデレーターがこのリクエストを処理中だゾ。少し待ってから確認してくれよな～",
                        ephemeral=True,
                    ),
                    timeout=15.0,
                )
            except (
                discord.NotFound,
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                pass
            return

        timeout_note = ""
        if self.selected_seconds > 0 and self.selected_label is not None:
            rv.cog.set_timeout(rv.guild_id, rv.requester_id, self.selected_seconds)
            timeout_note = f"（再申請制限: **{self.selected_label}**）"

        embed = rv._build_embed("拒否", discord.Color.red(), interaction.user.id)
        if timeout_note:
            embed.add_field(name="申請制限", value=self.selected_label, inline=False)

        if self.request_message is not None:
            try:
                await self.request_message.edit(embed=embed, view=None)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass

        try:
            await interaction.edit_original_response(
                content=f"リクエストを拒否したゾ。{timeout_note}", view=None
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass
        if self.request_message is not None:
            try:
                await self.request_message.channel.send(
                    f"❌ <@{rv.requester_id}> のスピーカーリクエストは拒否されたゾ。（対応: <@{interaction.user.id}>）{timeout_note}"
                )
            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass


class StageRequestView(discord.ui.View):
    """スピーカーリクエストに対する承認・拒否ボタン View。"""

    def __init__(
        self,
        cog: StageRequestCog,
        guild_id: int,
        stage_channel_id: int,
        requester_id: int,
        reason: str | None,
    ) -> None:
        super().__init__(timeout=1800)
        self.cog = cog
        self.bot = cog.bot
        self.guild_id = guild_id
        self.stage_channel_id = stage_channel_id
        self.requester_id = requester_id
        self.reason = reason
        self._handled = False
        self._lock = asyncio.Lock()
        self._message: discord.Message | None = None
        self._terminal_status: tuple[str, discord.Color] | None = None

    async def _edit_status_message(
        self, status: str, color: discord.Color, moderator_id: int | None = None
    ) -> None:
        msg = self._message
        if msg is None:
            return
        try:
            await msg.edit(
                embed=self._build_embed(status, color, moderator_id),
                view=None,
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    async def on_timeout(self) -> None:
        async with self._lock:
            if self._handled:
                return
            self._handled = True
            self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
        await self._edit_status_message("期限切れ", discord.Color.light_grey())

    def _build_embed(
        self, status: str, color: discord.Color, moderator_id: int | None = None
    ) -> discord.Embed:
        embed = discord.Embed(
            title=f"🎙️ スピーカーリクエスト（{status}）",
            description=f"要請者: <@{self.requester_id}>",
            color=color,
        )
        if self.reason:
            embed.add_field(name="理由・ひとこと", value=self.reason, inline=False)
        if moderator_id is not None:
            embed.add_field(
                name="対応モデレーター", value=f"<@{moderator_id}>", inline=False
            )
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_user_allowed_in_guild(
            interaction.user, self.bot.storage, self.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="承認", emoji="✅", style=discord.ButtonStyle.success)
    async def approve_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_moderate_stage(interaction.user, self.bot, self.guild_id):
            await interaction.response.send_message(
                "承認・拒否はステージモデレーターまたは管理者のみ実行できるゾ。",
                ephemeral=True,
            )
            return
        if self._handled or self.is_finished():
            await interaction.response.defer()
            return

        guild = interaction.guild
        if guild is None:
            return

        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            return
        if not can_moderate_stage(interaction.user, self.cog.bot, self.guild_id):
            try:
                await interaction.followup.send(
                    "この操作はステージモデレーターまたは管理者のみ実行できるゾ。",
                    ephemeral=True,
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            return

        fetched_member: discord.Member | None = None
        fetch_not_found = False
        fetch_member_fn = getattr(guild, "fetch_member", None)
        if callable(fetch_member_fn):
            try:
                fetched_member = await asyncio.wait_for(
                    fetch_member_fn(self.requester_id), timeout=15.0
                )
            except discord.NotFound:
                fetched_member = None
                fetch_not_found = True
            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                try:
                    await interaction.followup.send(
                        "メンバー情報の一時取得に失敗したゾ。少し待ってから再度お試しください。",
                        ephemeral=True,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

        expired_reason: str | None = None
        no_perm = False
        async with self._lock:
            if self._handled or self.is_finished():
                return
            if not can_moderate_stage(interaction.user, self.cog.bot, self.guild_id):
                no_perm = True
        if no_perm:
            try:
                await asyncio.wait_for(
                    interaction.followup.send(
                        "この操作はステージモデレーターまたは管理者のみ実行できるゾ。",
                        ephemeral=True,
                    ),
                    timeout=15.0,
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            return
        async with self._lock:
            if self._handled or self.is_finished():
                return
            if not can_moderate_stage(interaction.user, self.cog.bot, self.guild_id):
                return
            cached_member = None if fetch_not_found else guild.get_member(self.requester_id)
            if not callable(fetch_member_fn):
                fetched_member = cached_member
            member = cached_member or fetched_member
            perm_member = fetched_member or cached_member
            if member is None or perm_member is None:
                self._handled = True
                self.stop()
                self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                expired_reason = "要請者がサーバーから見つからないため、このリクエストを失効にしたゾ。"
            elif (
                member.voice is None
                or member.voice.channel is None
                or member.voice.channel.id != self.stage_channel_id
            ):
                self._handled = True
                self.stop()
                self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                expired_reason = "要請者がすでにこのステージチャンネルから退室しているため、このリクエストを失効にしたゾ。"
            elif not getattr(member.voice, "suppress", True):
                self._handled = True
                self.stop()
                self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                expired_reason = "要請者はすでにスピーカーになっているため、このリクエストを終了したゾ。"
            elif (
                callable(getattr(member.voice.channel, "permissions_for", None))
                and not member.voice.channel.permissions_for(perm_member).request_to_speak
            ):
                self._handled = True
                self.stop()
                self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                expired_reason = "要請者にこのステージでの発言リクエスト権限がないため、このリクエストを失効にしたゾ。"
            elif isinstance(self.cog.get_timeout_until(self.guild_id, self.requester_id), (int, float)):
                self._handled = True
                self.stop()
                self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                expired_reason = "要請者が現在タイムアウト期間中のため、このリクエストを失効にしたゾ。"
            else:
                self._handled = True
        if expired_reason is not None:
            try:
                await interaction.edit_original_response(
                    embed=self._build_embed("失効", discord.Color.light_grey(), interaction.user.id),
                    view=None,
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            try:
                await interaction.followup.send(expired_reason, ephemeral=True)
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            return

        succeeded = False
        reopen_handled = True
        try:
            await asyncio.wait_for(
                member.edit(
                    suppress=False,
                    reason=f"ステージスピーカーリクエスト承認 (by {interaction.user})",
                ),
                timeout=15.0,
            )
            succeeded = True
        except discord.Forbidden:
            try:
                await asyncio.wait_for(
                    interaction.followup.send(
                        "Bot にステージでスピーカーを招待する権限（メンバーをミュート/移動）がないゾ。",
                        ephemeral=True,
                    ),
                    timeout=15.0,
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            return
        except (
            discord.HTTPException,
            discord.RateLimited,
            aiohttp.ClientError,
            TimeoutError,
        ) as exc:
            # 通信タイムアウト等で実際には招待が通っていた／あるいは要請者が退出した場合を区別して処理する
            fresh_member = guild.get_member(self.requester_id) or member
            left_or_moved = (
                fresh_member.voice is None
                or fresh_member.voice.channel is None
                or fresh_member.voice.channel.id != self.stage_channel_id
            )
            already_speaker = (
                not left_or_moved
                and not getattr(fresh_member.voice, "suppress", True)
            )
            if left_or_moved or already_speaker:
                reopen_handled = False
                async with self._lock:
                    self.stop()
                    self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                status_text = "失効" if left_or_moved else "承認済み"
                status_color = discord.Color.light_grey() if left_or_moved else discord.Color.green()
                mod_id = interaction.user.id if left_or_moved else None
                try:
                    await asyncio.wait_for(
                        interaction.edit_original_response(
                            embed=self._build_embed(status_text, status_color, mod_id),
                            view=None,
                        ),
                        timeout=15.0,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            try:
                await asyncio.wait_for(
                    interaction.followup.send(
                        f"スピーカー招待の送信に失敗したゾ: {exc}",
                        ephemeral=True,
                    ),
                    timeout=15.0,
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            return
        finally:
            if not succeeded and reopen_handled:
                final_embed: discord.Embed | None = None
                async with self._lock:
                    if self.is_finished():
                        # member.edit 待機中に View がタイムアウトした場合、_pending_requests 永久残留を防止する
                        self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                        final_embed = self._build_embed("期限切れ", discord.Color.light_grey())
                    else:
                        fresh_member = guild.get_member(self.requester_id) or member
                        left_now = (
                            fresh_member.voice is None
                            or fresh_member.voice.channel is None
                            or fresh_member.voice.channel.id != self.stage_channel_id
                        )
                        already_spk_now = not left_now and not getattr(fresh_member.voice, "suppress", True)
                        if left_now or already_spk_now:
                            self.stop()
                            self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
                            st_text = "失効" if left_now else "承認済み"
                            st_color = discord.Color.light_grey() if left_now else discord.Color.green()
                            final_embed = self._build_embed(st_text, st_color)
                        else:
                            self._handled = False
                if final_embed is not None:
                    try:
                        await asyncio.wait_for(
                            interaction.edit_original_response(
                                embed=final_embed,
                                view=None,
                            ),
                            timeout=15.0,
                        )
                    except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                        pass

        async with self._lock:
            self.stop()
            self.cog.clear_pending(self.guild_id, self.requester_id, expected_view=self)
        try:
            await asyncio.wait_for(
                interaction.edit_original_response(
                    embed=self._build_embed("承認済み", discord.Color.green(), interaction.user.id),
                    view=None,
                ),
                timeout=15.0,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass
        try:
            await interaction.followup.send(
                f"✅ <@{self.requester_id}> にスピーカー招待を送信したゾ！（承認: <@{interaction.user.id}>）"
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    @discord.ui.button(label="拒否", emoji="❌", style=discord.ButtonStyle.danger)
    async def reject_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_moderate_stage(interaction.user, self.bot, self.guild_id):
            await interaction.response.send_message(
                "承認・拒否はステージモデレーターまたは管理者のみ実行できるゾ。",
                ephemeral=True,
            )
            return
        if self._handled:
            await interaction.response.defer()
            return

        view = StageRejectTimeoutView(self, interaction.message)
        await interaction.response.send_message(
            "必要に応じて申請タイムアウトを選択し、「拒否を確定する」を押してください（無選択ならタイムアウトなしで拒否）。",
            view=view,
            ephemeral=True,
        )


class StageHandRaisePromptView(discord.ui.View):
    """手を挙げたユーザーにボット経由申請を提案するプロンプト View。"""

    def __init__(
        self,
        cog: StageRequestCog,
        guild_id: int,
        stage_channel_id: int,
        requester_id: int,
    ) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.guild_id = guild_id
        self.stage_channel_id = stage_channel_id
        self.requester_id = requester_id
        self._handled = False

    @discord.ui.button(label="許可（申請する）", emoji="✅", style=discord.ButtonStyle.success)
    async def allow_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "本人のみ操作できるゾ。", ephemeral=True
            )
            return
        if not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, self.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        if self._handled:
            await interaction.response.defer()
            return

        if self.cog.is_pending(self.guild_id, self.requester_id):
            await interaction.response.send_message(
                "すでに承認待ちのリクエストがあるゾ。", ephemeral=True
            )
            return

        timeout_until = self.cog.get_timeout_until(self.guild_id, self.requester_id)
        if timeout_until is not None:
            ts = int(timeout_until)
            await interaction.response.send_message(
                f"兄貴のスピーカーリクエストは現在タイムアウト期間中ゾ。ボット経由での申請はできないゾ（解除: <t:{ts}:R>）",
                ephemeral=True,
            )
            return

        member: discord.Member | None = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else (
                interaction.guild.get_member(self.requester_id)
                if interaction.guild is not None
                else None
            )
        )
        if (
            member is None
            or member.voice is None
            or member.voice.channel is None
            or member.voice.channel.id != self.stage_channel_id
        ):
            self._handled = True
            self.stop()
            await interaction.response.send_message(
                "現在このステージチャンネルに接続していないため申請できないゾ。",
                ephemeral=True,
            )
            return

        channel = self.cog.bot.get_channel(self.stage_channel_id)
        if not isinstance(channel, discord.StageChannel):
            self._handled = True
            self.stop()
            await interaction.response.send_message(
                "ステージチャンネルが見つからないため申請できないゾ。",
                ephemeral=True,
            )
            return

        if not member.voice.suppress:
            self._handled = True
            self.stop()
            await interaction.response.send_message(
                "すでにスピーカーとして参加しているゾ。",
                ephemeral=True,
            )
            return

        if not channel.permissions_for(member).request_to_speak:
            self._handled = True
            self.stop()
            await interaction.response.send_message(
                "このステージチャンネルでスピーカーをリクエストする権限がないゾ。",
                ephemeral=True,
            )
            return

        self._handled = True
        self.stop()
        # defer()/delete() 前に先行予約し、コマンド申請との同時送信による二重発行を防止する
        self.cog.add_pending(self.guild_id, self.requester_id, None)
        try:
            await asyncio.wait_for(interaction.response.defer(ephemeral=True), timeout=10.0)
            if interaction.message is not None:
                try:
                    await asyncio.wait_for(interaction.message.delete(), timeout=15.0)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass

            fresh_guild = interaction.guild
            fresh_member = (
                fresh_guild.get_member(self.requester_id) if fresh_guild is not None else None
            ) or (interaction.user if isinstance(interaction.user, discord.Member) else None)
            perm_member = (
                interaction.user if isinstance(interaction.user, discord.Member) else fresh_member
            )
            perms_fn = getattr(channel, "permissions_for", None)
            has_req_perm = (
                bool(perms_fn(perm_member).request_to_speak)
                if perm_member is not None and callable(perms_fn)
                else True
            )
            key = (self.guild_id, self.requester_id)
            if (
                fresh_member is None
                or fresh_member.voice is None
                or fresh_member.voice.channel is None
                or fresh_member.voice.channel.id != channel.id
                or not getattr(fresh_member.voice, "suppress", True)
                or not has_req_perm
                or isinstance(self.cog.get_timeout_until(self.guild_id, self.requester_id), (int, float))
            ):
                if key in self.cog._pending_requests and self.cog._pending_requests[key] is None:
                    self.cog.clear_pending(self.guild_id, self.requester_id)
                try:
                    await asyncio.wait_for(
                        interaction.followup.send(
                            "ステージから退出したか状態が変わったため、スピーカーリクエストを取り消したゾ。",
                            ephemeral=True,
                        ),
                        timeout=15.0,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return

            try:
                await self.cog.send_speaker_request(
                    channel=channel,
                    guild_id=self.guild_id,
                    requester_id=self.requester_id,
                    mention=True,
                    reason=None,
                )
            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                key = (self.guild_id, self.requester_id)
                if key in self.cog._pending_requests and self.cog._pending_requests[key] is None:
                    self.cog.clear_pending(self.guild_id, self.requester_id)
                try:
                    await asyncio.wait_for(
                        interaction.followup.send(
                            "スピーカーリクエストの送信に失敗したゾ（Bot のチャンネル送信権限を確認してくれよな～）。",
                            ephemeral=True,
                        ),
                        timeout=15.0,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
        except BaseException:
            key = (self.guild_id, self.requester_id)
            if key in self.cog._pending_requests and self.cog._pending_requests[key] is None:
                self.cog.clear_pending(self.guild_id, self.requester_id)
            raise

        try:
            await asyncio.wait_for(
                interaction.followup.send("ん、おかのした", ephemeral=True),
                timeout=15.0,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    @discord.ui.button(label="無視", emoji="🗑️", style=discord.ButtonStyle.secondary)
    async def ignore_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "本人のみ操作できるゾ。", ephemeral=True
            )
            return
        if self._handled:
            await interaction.response.defer()
            return
        self._handled = True
        self.stop()
        await interaction.response.defer()
        if interaction.message is not None:
            try:
                await interaction.message.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass


class StageRequestCog(commands.Cog):
    """ステージ内チャットでスピーカーリクエストを行う Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self._pending_requests: dict[tuple[int, int], StageRequestView | None] = {}
        self._request_timeouts: dict[tuple[int, int], float] = {}
        self._hand_raise_cooldowns: dict[tuple[int, int], float] = {}
        self._hand_raise_views: weakref.WeakSet[StageHandRaisePromptView] = weakref.WeakSet()

    async def cog_unload(self) -> None:
        for view in list(self._pending_requests.values()):
            if view is not None:
                view.stop()
        self._pending_requests.clear()
        for prompt_view in list(self._hand_raise_views):
            prompt_view.stop()
        self._hand_raise_views.clear()

    def is_pending(self, guild_id: int, user_id: int) -> bool:
        return (guild_id, user_id) in self._pending_requests

    def add_pending(
        self,
        guild_id: int,
        user_id: int,
        view: StageRequestView | None = None,
    ) -> None:
        self._pending_requests[(guild_id, user_id)] = view

    def clear_pending(
        self,
        guild_id: int,
        user_id: int,
        *,
        expected_view: StageRequestView | None = None,
    ) -> None:
        key = (guild_id, user_id)
        if expected_view is not None:
            current = self._pending_requests.get(key)
            if current is not expected_view:
                return
        self._pending_requests.pop(key, None)

    def get_timeout_until(self, guild_id: int, user_id: int) -> float | None:
        now = time.time()
        until = self._request_timeouts.get((guild_id, user_id))
        if until is None:
            get_cd = getattr(self.bot.storage, "get_user_cooldown", None)
            if callable(get_cd):
                persisted = get_cd(guild_id, user_id, "stage_request_timeout")
                if persisted is not None:
                    until = float(persisted[0])
                    if until > now:
                        self._request_timeouts[(guild_id, user_id)] = until
        if until is None:
            return None
        if until <= now:
            self._request_timeouts.pop((guild_id, user_id), None)
            return None
        return until

    def set_timeout(self, guild_id: int, user_id: int, seconds: int) -> None:
        now = time.time()
        until = now + seconds
        self._request_timeouts[(guild_id, user_id)] = until
        set_cd = getattr(self.bot.storage, "set_user_cooldown", None)
        if callable(set_cd):
            set_cd(guild_id, user_id, "stage_request_timeout", until, 0)
        if len(self._request_timeouts) > 5000:
            stale = [k for k, ts in self._request_timeouts.items() if ts <= now]
            for k in stale:
                del self._request_timeouts[k]
            while len(self._request_timeouts) > 5000:
                del self._request_timeouts[next(iter(self._request_timeouts))]

    async def send_speaker_request(
        self,
        *,
        channel: discord.StageChannel,
        guild_id: int,
        requester_id: int,
        mention: bool,
        reason: str | None,
    ) -> None:
        mention_text: str | None = None
        allowed_mentions = discord.AllowedMentions.none()
        if mention:
            settings = self.bot.storage.get_guild_settings(guild_id)
            if settings.stage_mod_role_ids:
                mention_text = " ".join(
                    f"<@&{rid}>" for rid in settings.stage_mod_role_ids
                )
                allowed_mentions = discord.AllowedMentions(roles=True)

        view = StageRequestView(
            self,
            guild_id=guild_id,
            stage_channel_id=channel.id,
            requester_id=requester_id,
            reason=reason,
        )
        self.add_pending(guild_id, requester_id, view)
        embed = view._build_embed("承認待ち", discord.Color.blurple())
        try:
            sent_msg = await asyncio.wait_for(
                channel.send(
                    content=mention_text,
                    embed=embed,
                    view=view,
                    allowed_mentions=allowed_mentions,
                ),
                timeout=15.0,
            )
        except BaseException:
            view.stop()
            self.clear_pending(guild_id, requester_id, expected_view=view)
            raise
        view._message = sent_msg
        if (view._handled or view.is_finished()) and view._terminal_status is not None:
            await view._edit_status_message(view._terminal_status[0], view._terminal_status[1])

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return
        guild_id = member.guild.id
        key = (guild_id, member.id)
        pending_view = self._pending_requests.get(key)
        if pending_view is not None:
            left_stage = (
                not isinstance(after.channel, discord.StageChannel)
                or after.channel.id != pending_view.stage_channel_id
            )
            became_speaker = not left_stage and not after.suppress
            if left_stage or became_speaker:
                should_edit = False
                st_text = "失効" if left_stage else "承認済み"
                st_color = discord.Color.light_grey() if left_stage else discord.Color.green()
                async with pending_view._lock:
                    if not pending_view._handled and not pending_view.is_finished():
                        pending_view._handled = True
                        pending_view._terminal_status = (st_text, st_color)
                        pending_view.stop()
                        self.clear_pending(guild_id, member.id, expected_view=pending_view)
                        should_edit = True
                if should_edit:
                    await pending_view._edit_status_message(st_text, st_color)
        if not isinstance(after.channel, discord.StageChannel):
            return
        if not after.suppress:
            return
        # 「手を挙げる」を新規に押した瞬間のみ反応
        if not (
            before.requested_to_speak_at is None
            and after.requested_to_speak_at is not None
        ):
            return

        if not is_user_allowed_in_guild(member, self.bot.storage, guild_id):
            return

        # すでに申請中なら何も言わない
        if self.is_pending(guild_id, member.id):
            return

        # 上げ下げ連打対策クールダウン
        now = time.monotonic()
        last_at = self._hand_raise_cooldowns.get(key, 0.0)
        if now - last_at < HAND_RAISE_COOLDOWN_SECONDS:
            return
        self._hand_raise_cooldowns[key] = now
        if len(self._hand_raise_cooldowns) > 5000:
            cutoff = now - HAND_RAISE_COOLDOWN_SECONDS
            stale = [k for k, ts in self._hand_raise_cooldowns.items() if ts < cutoff]
            for k in stale:
                del self._hand_raise_cooldowns[k]
            while len(self._hand_raise_cooldowns) > 5000:
                del self._hand_raise_cooldowns[next(iter(self._hand_raise_cooldowns))]

        # タイムアウト期間中かチェック
        timeout_until = self.get_timeout_until(guild_id, member.id)
        if timeout_until is not None:
            ts = int(timeout_until)
            try:
                await after.channel.send(
                    content=f"<@{member.id}> 兄貴のスピーカーリクエストは現在タイムアウト期間中ゾ。ボット経由での申請はできないゾ（解除: <t:{ts}:R>）",
                    allowed_mentions=discord.AllowedMentions(users=True),
                    delete_after=15,
                )
            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
            return

        # 申請確認プロンプトを投稿（60秒で自動消去）
        view = StageHandRaisePromptView(
            self,
            guild_id=guild_id,
            stage_channel_id=after.channel.id,
            requester_id=member.id,
        )
        self._hand_raise_views.add(view)
        try:
            await after.channel.send(
                content=f"<@{member.id}> モデレーターへスピーカーリクエストを送れるゾ！ドウスッペ...",
                view=view,
                allowed_mentions=discord.AllowedMentions(users=True),
                delete_after=60,
            )
        except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            view.stop()

    @app_commands.command(
        name="speaker_request",
        description="ステージチャンネル内でスピーカーへの招待をリクエストするゾ",
    )
    @app_commands.describe(
        mention="ステージモデレーターへメンションを飛ばすか（デフォルト: ON）",
        reason="リクエストの理由や話したい内容（任意）",
    )
    @app_commands.guild_only()
    async def speaker_request(
        self,
        interaction: discord.Interaction,
        mention: bool = True,
        reason: app_commands.Range[str, 1, 300] | None = None,
    ) -> None:
        guild = interaction.guild
        channel = interaction.channel
        if guild is None or not isinstance(channel, discord.StageChannel):
            await interaction.response.send_message(
                "このコマンドはステージチャンネル内のテキストチャットでのみ使用できるゾ。",
                ephemeral=True,
            )
            return

        member: discord.Member | None = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else guild.get_member(interaction.user.id)
        )
        if (
            member is None
            or member.voice is None
            or member.voice.channel is None
            or member.voice.channel.id != channel.id
        ):
            await interaction.response.send_message(
                "現在このステージチャンネルに接続していないため申請できないゾ。",
                ephemeral=True,
            )
            return

        if not member.voice.suppress:
            await interaction.response.send_message(
                "すでにスピーカーとして参加しているゾ。",
                ephemeral=True,
            )
            return

        if not channel.permissions_for(member).request_to_speak:
            await interaction.response.send_message(
                "このステージチャンネルでスピーカーをリクエストする権限がないゾ。",
                ephemeral=True,
            )
            return

        if self.is_pending(guild.id, interaction.user.id):
            await interaction.response.send_message(
                "すでに承認待ちのスピーカーリクエストがあるゾ。対応されるまで待ってくれよな～",
                ephemeral=True,
            )
            return

        timeout_until = self.get_timeout_until(guild.id, interaction.user.id)
        if timeout_until is not None:
            ts = int(timeout_until)
            await interaction.response.send_message(
                f"現在スピーカーリクエストが制限されているゾ（解除: <t:{ts}:F> / <t:{ts}:R>）。",
                ephemeral=True,
            )
            return

        # defer() 前に先行予約し、異クライアント同時送信による二重発行を防止する
        self.add_pending(guild.id, interaction.user.id, None)
        try:
            await asyncio.wait_for(interaction.response.defer(ephemeral=True), timeout=10.0)
            fresh_member = guild.get_member(interaction.user.id) or (
                interaction.user if isinstance(interaction.user, discord.Member) else None
            )
            perm_member = (
                interaction.user if isinstance(interaction.user, discord.Member) else fresh_member
            )
            perms_fn = getattr(channel, "permissions_for", None)
            has_req_perm = (
                bool(perms_fn(perm_member).request_to_speak)
                if perm_member is not None and callable(perms_fn)
                else True
            )
            key = (guild.id, interaction.user.id)
            if (
                fresh_member is None
                or fresh_member.voice is None
                or fresh_member.voice.channel is None
                or fresh_member.voice.channel.id != channel.id
                or not getattr(fresh_member.voice, "suppress", True)
                or not has_req_perm
                or isinstance(self.get_timeout_until(guild.id, interaction.user.id), (int, float))
            ):
                if key in self._pending_requests and self._pending_requests[key] is None:
                    self.clear_pending(guild.id, interaction.user.id)
                try:
                    await asyncio.wait_for(
                        interaction.followup.send(
                            "ステージから退出したか状態が変わったため、スピーカーリクエストを取り消したゾ。",
                            ephemeral=True,
                        ),
                        timeout=15.0,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            try:
                await self.send_speaker_request(
                    channel=channel,
                    guild_id=guild.id,
                    requester_id=interaction.user.id,
                    mention=mention,
                    reason=reason,
                )
            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                key = (guild.id, interaction.user.id)
                if key in self._pending_requests and self._pending_requests[key] is None:
                    self.clear_pending(guild.id, interaction.user.id)
                try:
                    await asyncio.wait_for(
                        interaction.followup.send(
                            "スピーカーリクエストの送信に失敗したゾ（Bot のチャンネル送信権限を確認してくれよな～）。",
                            ephemeral=True,
                        ),
                        timeout=15.0,
                    )
                except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
        except BaseException:
            key = (guild.id, interaction.user.id)
            if key in self._pending_requests and self._pending_requests[key] is None:
                self.clear_pending(guild.id, interaction.user.id)
            raise
        try:
            await asyncio.wait_for(
                interaction.followup.send(
                    "スピーカーリクエストを送信したゾ！", ephemeral=True
                ),
                timeout=15.0,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(StageRequestCog(bot))
