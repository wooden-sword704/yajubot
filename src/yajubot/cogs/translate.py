"""ガバガバ翻訳（多段階逆翻訳）コマンドおよびコンテキストメニューを提供する Cog。"""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.cogs.binjou import (
    _BINJOU_WEBHOOK_CACHE,
    _get_or_create_binjou_webhook,
)
from yajubot.ratelimit import retry_on_ratelimit, safe_discord_call
from yajubot.cogs.proxy import (
    REPLY1_EMOJI,
    REPLY2_EMOJI,
    strip_invisible_meta,
    strip_reply_header,
)
from yajubot.translator import (
    TranslationError,
    TranslatorBackend,
    build_default_translator,
    gabagaba_translate,
)

logger = logging.getLogger(__name__)

MAX_TRANSLATE_LENGTH: int = 2000
DISCORD_MESSAGE_MAX_LENGTH: int = 2000
TRANSLATE_COOLDOWN_SECONDS: float = 10.0
TRANSLATE_TOTAL_TIMEOUT_SECONDS: float = 25.0
MAX_COOLDOWN_ENTRIES: int = 5000


class TranslateCog(commands.Cog):
    """既存メッセージまたは入力テキストをガバガバ翻訳（逆翻訳）する Cog。"""

    def __init__(
        self,
        bot: YajuBot,
        *,
        translator: TranslatorBackend | None = None,
    ) -> None:
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None
        self._unloaded: bool = False
        self._translate_semaphore = asyncio.Semaphore(4)
        self._user_cooldowns: dict[int, float] = {}
        self._translator: TranslatorBackend = translator or build_default_translator(
            self._get_session
        )
        self._context_menu = app_commands.ContextMenu(
            name="[令和最新版]ガバガバ翻訳",
            callback=self.gabagaba_context_menu,
        )

    def _get_session(self) -> aiohttp.ClientSession:
        if self._unloaded:
            raise TranslationError("翻訳機能は現在停止中です。")
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self._context_menu)

    async def cog_unload(self) -> None:
        self._unloaded = True
        self.bot.tree.remove_command(
            self._context_menu.name, type=self._context_menu.type
        )
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    @staticmethod
    def _build_reply_header(
        raw_text: str,
        executor: discord.abc.User,
        source_message: discord.Message | None = None,
    ) -> str:
        executor_mention = getattr(
            executor, "mention", f"@{getattr(executor, 'display_name', 'user')}"
        )
        if source_message is not None:
            has_attachments = bool(getattr(source_message, "attachments", None))
            if has_attachments:
                content_text = "添付ファイル"
            else:
                single_line = " ".join(strip_reply_header(raw_text).split())
                if single_line:
                    content_text = (
                        single_line[:32] + "..."
                        if len(single_line) > 35
                        else single_line
                    )
                elif getattr(source_message, "embeds", None):
                    content_text = "埋め込み"
                else:
                    content_text = "メッセージ"
            content_text = content_text.replace("\\", "\\\\").replace("[", r"\[").replace("]", r"\]")
            return f"{REPLY1_EMOJI}{REPLY2_EMOJI}{executor_mention} :[{content_text}]({source_message.jump_url})"

        single_line = " ".join(raw_text.split())
        snippet = (
            single_line[:32] + "..." if len(single_line) > 35 else single_line
        )
        return f"{REPLY1_EMOJI}{REPLY2_EMOJI}{executor_mention} :{snippet}"

    def _check_and_reserve_cooldown(self, user_id: int) -> float | None:
        """ユーザー単位の共通クールダウン（10秒）を確認し、通過時は予約して None を返す。制限中なら残り秒数を返す。"""
        now = time.monotonic()
        prev = self._user_cooldowns.get(user_id)
        if prev is not None:
            elapsed = now - prev
            if elapsed < TRANSLATE_COOLDOWN_SECONDS:
                return TRANSLATE_COOLDOWN_SECONDS - elapsed
        self._user_cooldowns.pop(user_id, None)
        self._user_cooldowns[user_id] = now
        while len(self._user_cooldowns) > MAX_COOLDOWN_ENTRIES:
            oldest = next(iter(self._user_cooldowns))
            del self._user_cooldowns[oldest]
        return None

    async def _execute_translate(
        self,
        interaction: discord.Interaction,
        raw_text: str,
        *,
        source_message: discord.Message | None = None,
    ) -> None:
        suppress_embeds = False
        in_guild = isinstance(interaction.guild, discord.Guild) or isinstance(
            getattr(interaction, "guild_id", None), int
        )
        if in_guild:
            channel_obj = interaction.channel
            member: discord.Member | None = (
                interaction.user
                if isinstance(interaction.user, discord.Member)
                else (
                    interaction.guild.get_member(interaction.user.id)
                    if isinstance(interaction.guild, discord.Guild)
                    and hasattr(interaction.user, "id")
                    else None
                )
            )
            if (
                channel_obj is None
                or not isinstance(member, discord.Member)
                or not hasattr(channel_obj, "permissions_for")
            ):
                await interaction.response.send_message(
                    "このチャンネルの送信権限を確認できなかったゾ。",
                    ephemeral=True,
                )
                return
            perms = channel_obj.permissions_for(member)
            if not isinstance(perms, discord.Permissions):
                await interaction.response.send_message(
                    "このチャンネルの送信権限を確認できなかったゾ。",
                    ephemeral=True,
                )
                return
            is_locked_thread = (
                isinstance(channel_obj, discord.Thread)
                and getattr(channel_obj, "locked", False)
                and not perms.manage_threads
            )
            can_send = (
                perms.view_channel
                and not is_locked_thread
                and (
                    perms.send_messages_in_threads
                    if isinstance(channel_obj, discord.Thread)
                    else perms.send_messages
                )
            )
            if not can_send:
                await interaction.response.send_message(
                    "このチャンネルでメッセージを送信する権限がないゾ。",
                    ephemeral=True,
                )
                return
            suppress_embeds = not perms.embed_links

        cleaned = strip_invisible_meta(strip_reply_header(raw_text)).strip()
        if not cleaned:
            await interaction.response.send_message(
                "翻訳するテキストがないやん！",
                ephemeral=True,
            )
            return

        if len(cleaned) > MAX_TRANSLATE_LENGTH:
            await interaction.response.send_message(
                f"長スギィ！（{MAX_TRANSLATE_LENGTH}文字以内の文章にしてくれよな～）",
                ephemeral=True,
            )
            return

        prev_cooldown = self._user_cooldowns.get(interaction.user.id)
        remaining = self._check_and_reserve_cooldown(interaction.user.id)
        if remaining is not None:
            await interaction.response.send_message(
                f"連打しすぎだゾ！あと {remaining:.1f} 秒待ってから試してくれよな～",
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
        ) as exc:
            logger.warning("ガバガバ翻訳の defer に失敗しました: %s", exc)
            if prev_cooldown is None:
                self._user_cooldowns.pop(interaction.user.id, None)
            else:
                self._user_cooldowns[interaction.user.id] = prev_cooldown
            return

        async def _run_with_semaphore() -> str:
            async with self._translate_semaphore:
                return await gabagaba_translate(
                    cleaned,
                    self._translator,
                    timeout_seconds=TRANSLATE_TOTAL_TIMEOUT_SECONDS,
                )

        try:
            translated = await asyncio.wait_for(
                _run_with_semaphore(),
                timeout=TRANSLATE_TOTAL_TIMEOUT_SECONDS,
            )
        except (TranslationError, RuntimeError, TimeoutError) as exc:
            logger.warning("ガバガバ翻訳に失敗しました: %s", exc)
            try:
                await interaction.delete_original_response()
            except (
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                pass
            await safe_discord_call(
                lambda: interaction.followup.send(
                    "翻訳に失敗しちゃっ...たぁ！ちょ、ちょ、ちょっと待って下さい！待って！助けて！待って下さい！お願いします！ｱｱｱｱｱｱｱｱ！",
                    ephemeral=True,
                ),
                context="translate.error_followup",
            )
            return

        header = self._build_reply_header(
            cleaned, interaction.user, source_message=source_message
        )

        safe_translated = strip_invisible_meta(translated)
        output = f"{header}\n{safe_translated}"[:DISCORD_MESSAGE_MAX_LENGTH]
        bot_user = self.bot.user
        channel = interaction.channel
        webhook_channel: discord.TextChannel | None = None
        thread: discord.abc.Snowflake = discord.utils.MISSING

        if isinstance(channel, discord.TextChannel):
            webhook_channel = channel
        elif isinstance(channel, discord.Thread) and isinstance(
            channel.parent, discord.TextChannel
        ):
            webhook_channel = channel.parent
            thread = channel

        if bot_user is not None and webhook_channel is not None:
            try:
                webhook = await _get_or_create_binjou_webhook(
                    webhook_channel, bot_user.id
                )
                send_kwargs: dict[str, object] = {
                    "content": output,
                    "thread": thread,
                    "allowed_mentions": discord.AllowedMentions.none(),
                }
                if suppress_embeds:
                    send_kwargs["suppress_embeds"] = True
                try:
                    await retry_on_ratelimit(
                        lambda: webhook.send(**send_kwargs),
                        context="translate.webhook_send",
                        retry_network_errors=False,
                    )
                except discord.NotFound as exc:
                    if getattr(exc, "code", None) != 10015:
                        raise
                    _BINJOU_WEBHOOK_CACHE.pop(webhook_channel.id, None)
                    webhook = await _get_or_create_binjou_webhook(
                        webhook_channel, bot_user.id
                    )
                    await retry_on_ratelimit(
                        lambda: webhook.send(**send_kwargs),
                        context="translate.webhook_send_retry",
                        retry_network_errors=False,
                    )
                try:
                    await interaction.delete_original_response()
                except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
                return
            except (
                discord.Forbidden,
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ) as exc:
                logger.warning(
                    "ガバガバ翻訳の Webhook 送信に失敗したため通常応答へフォールバックします: %s",
                    exc,
                )

        followup_kwargs: dict[str, object] = {
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if suppress_embeds:
            followup_kwargs["suppress_embeds"] = True
        await safe_discord_call(
            lambda: interaction.followup.send(
                output,
                **followup_kwargs,
            ),
            context="translate.followup_send",
            retry_network_errors=False,
        )

    async def gabagaba_context_menu(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        """既存メッセージを右クリック→アプリからガバガバ翻訳する。"""
        await self._execute_translate(
            interaction, message.content, source_message=message
        )

    @app_commands.command(
        name="translate",
        description="ガバガバ翻訳をする",
    )
    @app_commands.describe(text="ガバガバ翻訳したい日本語テキスト")
    async def translate_slash(
        self,
        interaction: discord.Interaction,
        text: str,
    ) -> None:
        """スラッシュコマンドからテキスト入力でガバガバ翻訳する。"""
        await self._execute_translate(interaction, text)


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(TranslateCog(bot))
