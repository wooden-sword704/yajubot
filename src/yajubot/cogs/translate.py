"""ガバガバ翻訳（多段階逆翻訳）コマンドおよびコンテキストメニューを提供する Cog。"""

from __future__ import annotations

import asyncio
import logging
import weakref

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
        self._webhook_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._translator: TranslatorBackend = translator or build_default_translator(
            self._get_session
        )
        self._context_menu = app_commands.ContextMenu(
            name="[令和最新版]ガバガバ翻訳",
            callback=self.gabagaba_context_menu,
        )
        # ContextMenu デコレータ相当のクールダウンを付与（ユーザーごとに10秒）
        app_commands.checks.cooldown(1, 10.0, key=lambda i: i.user.id)(
            self._context_menu
        )

    def _get_session(self) -> aiohttp.ClientSession:
        if self._unloaded:
            raise TranslationError("翻訳機能は現在停止中です。")
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    def _get_webhook_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._webhook_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._webhook_locks[channel_id] = lock
        return lock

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

    async def _execute_translate(
        self,
        interaction: discord.Interaction,
        raw_text: str,
        *,
        source_message: discord.Message | None = None,
    ) -> None:
        if (
            interaction.channel is not None
            and isinstance(interaction.user, discord.Member)
            and hasattr(interaction.channel, "permissions_for")
        ):
            perms = interaction.channel.permissions_for(interaction.user)
            if isinstance(perms, discord.Permissions):
                is_locked_thread = (
                    isinstance(interaction.channel, discord.Thread)
                    and getattr(interaction.channel, "locked", False)
                    and not perms.manage_threads
                )
                can_send = (
                    perms.view_channel
                    and not is_locked_thread
                    and (
                        perms.send_messages_in_threads
                        if isinstance(interaction.channel, discord.Thread)
                        else perms.send_messages
                    )
                )
                if not can_send:
                    await interaction.response.send_message(
                        "このチャンネルでメッセージを送信する権限がないゾ。",
                        ephemeral=True,
                    )
                    return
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

        await interaction.response.defer()

        try:
            async with self._translate_semaphore:
                translated = await gabagaba_translate(
                    cleaned,
                    self._translator,
                )
        except (TranslationError, RuntimeError) as exc:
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
                try:
                    await retry_on_ratelimit(
                        lambda: webhook.send(
                            content=output,
                            thread=thread,
                            allowed_mentions=discord.AllowedMentions.none(),
                        ),
                        context="translate.webhook_send",
                        retry_network_errors=False,
                    )
                except discord.NotFound:
                    _BINJOU_WEBHOOK_CACHE.pop(webhook_channel.id, None)
                    webhook = await _get_or_create_binjou_webhook(
                        webhook_channel, bot_user.id
                    )
                    await retry_on_ratelimit(
                        lambda: webhook.send(
                            content=output,
                            thread=thread,
                            allowed_mentions=discord.AllowedMentions.none(),
                        ),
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

        await safe_discord_call(
            lambda: interaction.followup.send(
                output,
                allowed_mentions=discord.AllowedMentions.none(),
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
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: i.user.id)
    async def translate_slash(
        self,
        interaction: discord.Interaction,
        text: str,
    ) -> None:
        """スラッシュコマンドからテキスト入力でガバガバ翻訳する。"""
        await self._execute_translate(interaction, text)


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(TranslateCog(bot))
