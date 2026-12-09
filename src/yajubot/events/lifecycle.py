"""Bot の接続状態やサーバー参加・離脱などのライフサイクルイベントを処理する Cog。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from yajubot.bot import YajuBot

logger = logging.getLogger(__name__)


def format_status_uptime(started_at: datetime, now: datetime | None = None) -> str:
    """ステータス表示用の稼働時間文字列を返す（分単位）。"""
    current = now or datetime.now(timezone.utc)
    total_minutes = max(0, int((current - started_at).total_seconds()) // 60)
    days, rem = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem, 60)

    parts: list[str] = []
    if days:
        parts.append(f"{days}日")
    if hours or parts:
        parts.append(f"{hours}時間")
    parts.append(f"{minutes}分")
    return " ".join(parts)


class LifecycleEvents(commands.Cog):
    """起動完了・サーバー参加などの基本イベントハンドラ。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self._initialized = False
        self._unloaded = False
        self._escrow_recovery_task: asyncio.Task[tuple[int, int, int]] | None = None

    async def cog_unload(self) -> None:
        self._unloaded = True
        tasks_to_wait: list[asyncio.Task[object]] = []
        if self._status_task.is_running():
            t = self._status_task.get_task()
            self._status_task.cancel()
            if t is not None and not t.done():
                tasks_to_wait.append(t)
        if self._daily_backup_task.is_running():
            t = self._daily_backup_task.get_task()
            self._daily_backup_task.cancel()
            if t is not None and not t.done():
                tasks_to_wait.append(t)
        if (
            self._escrow_recovery_task is not None
            and not self._escrow_recovery_task.done()
        ):
            self._escrow_recovery_task.cancel()
            tasks_to_wait.append(self._escrow_recovery_task)
        if tasks_to_wait:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_wait, return_exceptions=True),
                    timeout=5.0,
                )
            except TimeoutError:
                logger.warning("LifecycleEvents のバックグラウンドタスク終了待機がタイムアウトしました。")

    async def _update_presence(self) -> None:
        uptime = format_status_uptime(self.bot.started_at)
        try:
            await self.bot.change_presence(
                activity=discord.Activity(
                    type=discord.ActivityType.watching,
                    name=f"/help | {uptime}",
                )
            )
        except Exception:
            logger.debug("ステータスの更新に失敗しました。", exc_info=True)

    @tasks.loop(minutes=1)
    async def _status_task(self) -> None:
        await self._update_presence()

    @_status_task.before_loop
    async def _before_status_task(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=1)
    async def _daily_backup_task(self) -> None:
        if getattr(self.bot.storage, "is_closed", False):
            return
        try:
            await asyncio.to_thread(self.bot.storage.snapshot_role_toggle_backup)
        except Exception:
            logger.warning("日次ロールバックアップの定期実行に失敗しました。", exc_info=True)

    @_daily_backup_task.before_loop
    async def _before_daily_backup_task(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        user = self.bot.user
        if (
            user is None
            or self.bot.is_closed() is True
            or getattr(self.bot, "_closing", False) is True
            or getattr(self.bot, "_resetting_storage", False) is True
            or self._unloaded
        ):
            return

        if not self._initialized:
            self._initialized = True
            logger.info(
                "ログイン完了: %s (ID: %s) / 参加サーバー数: %d",
                user,
                user.id,
                len(self.bot.guilds),
            )
            target_guild_id = self.bot.config.guild_id
            if (
                target_guild_id is not None
                and self.bot.get_guild(target_guild_id) is None
            ):
                joined = ", ".join(
                    f"{g.name} (ID: {g.id})" for g in self.bot.guilds
                ) or "なし"
                logger.warning(
                    "DISCORD_GUILD_ID (%s) に一致する参加サーバーが見つかりません。"
                    "チャンネル ID 等を指定していないか確認してください。参加中サーバー: %s",
                    target_guild_id,
                    joined,
                )
            await self._update_presence()
            if (
                self.bot.is_closed() is True
                or getattr(self.bot, "_closing", False) is True
                or getattr(self.bot, "_resetting_storage", False) is True
                or self._unloaded
            ):
                return
            if not self._status_task.is_running():
                self._status_task.start()
            if not self._daily_backup_task.is_running():
                self._daily_backup_task.start()
        else:
            logger.info("Gateway に再接続しました: %s", user)
            await self._update_presence()
            if (
                self.bot.is_closed() is True
                or getattr(self.bot, "_closing", False) is True
                or getattr(self.bot, "_resetting_storage", False) is True
                or self._unloaded
            ):
                return
            if not self._status_task.is_running():
                self._status_task.start()
            if not self._daily_backup_task.is_running():
                self._daily_backup_task.start()

        if (
            self.bot.is_closed() is True
            or getattr(self.bot, "_closing", False) is True
            or getattr(self.bot, "_resetting_storage", False) is True
            or self._unloaded
        ):
            return
        if (
            self._escrow_recovery_task is None
            or self._escrow_recovery_task.done()
        ):
            recover_fn = getattr(
                self.bot, "recover_pending_role_purchase_escrows", None
            )
            if callable(recover_fn):
                async def _run_escrow_recovery() -> None:
                    try:
                        await recover_fn()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("ロール購入エスクロー自動リカバリの実行中に予期しないエラーが発生しました。")

                self._escrow_recovery_task = asyncio.create_task(_run_escrow_recovery())
                self.bot._escrow_recovery_task = self._escrow_recovery_task

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        logger.info(
            "新しいサーバーに参加しました: %s (ID: %s, メンバー数: %s)",
            guild.name,
            guild.id,
            guild.member_count,
        )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        logger.info("サーバーから退出しました: %s (ID: %s)", guild.name, guild.id)


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(LifecycleEvents(bot))
