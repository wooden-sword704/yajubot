"""Bot 本体・拡張機能（Cog/Event）の自動読み込み・スラッシュコマンド同期を管理するモジュール。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import pkgutil
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.config import BotConfig
from yajubot.ratelimit import extract_retry_after
from yajubot.storage import ProxyStorage, is_user_allowed_in_guild, set_configured_owner_user_id

logger = logging.getLogger(__name__)


def discover_extensions(package_name: str, package_dir: Path) -> list[str]:
    """指定パッケージ配下から自動ロード対象の拡張モジュール名一覧を返す。

    先頭が `_` で始まるモジュール（`__init__.py` や `_helper.py` 等）は除外し、
    読み込み順を安定させるためソートして返す。
    """
    if not package_dir.is_dir():
        return []

    modules = [
        f"{package_name}.{module_info.name}"
        for module_info in pkgutil.iter_modules([str(package_dir)])
        if not module_info.name.startswith("_")
    ]
    return sorted(modules)


async def _send_ephemeral_error(
    interaction: discord.Interaction, message: str
) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
        logger.debug("エラー応答の送信に失敗しました（応答期限切れ等）。")


class YajuCommandTree(app_commands.CommandTree):
    """全スラッシュコマンド共通のエラーハンドリングと権限チェックを備えた CommandTree。"""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.guild_id is not None:
            storage = getattr(self.client, "storage", None)
            if not is_user_allowed_in_guild(
                interaction.user, storage, interaction.guild_id
            ):
                if interaction.type != discord.InteractionType.autocomplete:
                    await _send_ephemeral_error(
                        interaction,
                        "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                    )
                return False
        return True

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
        /,
    ) -> None:
        command = interaction.command
        if command is not None and command._has_any_error_handlers():
            return

        command_name = command.qualified_name if command is not None else "unknown"
        original = (
            error.original
            if isinstance(error, app_commands.CommandInvokeError)
            else error
        )

        if isinstance(original, app_commands.CommandOnCooldown):
            message = (
                f"冷えてるか～？（レート制限） "
                f"あと {original.retry_after:.1f} 秒待ってから再試行してくれよな～頼むよ～"
            )
        elif isinstance(original, discord.RateLimited):
            message = (
                f"冷えてるか～？（レート制限） "
                f"あと {original.retry_after:.1f} 秒待ってからやり直してくれよな～頼むよ～"
            )
        elif isinstance(original, discord.HTTPException) and getattr(original, "status", None) == 429:
            message = "冷えてるか～？（レート制限） ちょっと時間をおいてからやり直してくれよな～頼むよ～"
        elif isinstance(original, app_commands.MissingPermissions):
            message = "実行権限がありませんねぇスギィ！"
        elif isinstance(original, app_commands.BotMissingPermissions):
            message = "これマジ？上半身に比べてボット権限が貧弱すぎるだろ…"
        elif isinstance(original, app_commands.CheckFailure):
            if interaction.response.is_done():
                return
            message = "このコマンドを実行する条件確認できず"
        elif isinstance(original, discord.NotFound) and getattr(original, "code", None) == 10062:
            logger.warning(
                "スラッシュコマンド '/%s' の応答期限（3秒）を超過したため応答できませんでした (Unknown interaction: 10062)。",
                command_name,
            )
            return
        else:
            logger.error(
                "スラッシュコマンド '/%s' の実行中にエラーが発生しました。",
                command_name,
                exc_info=original,
            )
            message = "コマンドの実行中にエラーが発生しました。時間をおいて再度お試しください。"

        await _send_ephemeral_error(interaction, message)


class YajuBot(commands.Bot):
    """yajubot のメイン Bot クラス。"""

    def __init__(
        self,
        config: BotConfig,
        *,
        storage: ProxyStorage | None = None,
    ) -> None:
        intents = discord.Intents.default()
        # Message Content Intent を有効化（Developer Portalで有効化されている場合、メッセージ本文が取得可能）
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            tree_cls=YajuCommandTree,
            help_command=None,
            # 1GB RAM / 9000人規模環境向けにメモリ消費を抑制
            max_messages=200,
            chunk_guilds_at_startup=False,
        )
        self.config = config
        set_configured_owner_user_id(config.owner_user_id)
        self.started_at: datetime = datetime.now(timezone.utc)
        self.storage: ProxyStorage = storage or ProxyStorage()
        self.debug_next_omikuji_tier: str | None = None
        self.debug_next_slot_outcome: str | None = None
        self.debug_next_shinkei_result: str | None = None
        self.debug_restart_requested: bool = False
        self._sync_lock = asyncio.Lock()

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            try:
                from yajubot.cogs.admin import _ADMIN_BACKGROUND_TASKS
                pending = [t for t in list(_ADMIN_BACKGROUND_TASKS) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                _ADMIN_BACKGROUND_TASKS.clear()
            except Exception:
                pass
            try:
                self.storage.close()
            except Exception:
                logger.debug("ストレージのクローズ中にエラーが発生しました。", exc_info=True)

    async def load_extensions_from(
        self, package_name: str, package_dir: Path
    ) -> list[str]:
        """指定ディレクトリ内の拡張モジュールをすべてロードする。"""
        extensions = discover_extensions(package_name, package_dir)
        for ext in extensions:
            try:
                await self.load_extension(ext)
                logger.info("拡張機能を読み込みました: %s", ext)
            except Exception:
                logger.exception("拡張機能の読み込みに失敗しました: %s", ext)
                raise
        return extensions

    def _compute_command_tree_hash(
        self, *, guild: discord.abc.Snowflake | None = None
    ) -> str:
        """現在のコマンドツリー定義のハッシュ値を算出する。"""
        cmds = self.tree.get_commands(guild=guild)
        payload = {
            "target": str(guild.id) if guild is not None else "global",
            "commands": sorted(
                [cmd.to_dict(self.tree) for cmd in cmds],
                key=lambda item: (str(item.get("type", "")), str(item.get("name", ""))),
            ),
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    async def sync_commands(
        self, *, force: bool = False
    ) -> list[app_commands.AppCommand]:
        """設定に応じてギルド限定またはグローバルでスラッシュコマンドを同期する。

        コマンド定義のハッシュが前回同期時と一致する場合は API 呼び出しをスキップする。
        """
        async with self._sync_lock:
            guild: discord.Object | None = None
            if self.config.guild_id is not None:
                guild = discord.Object(id=self.config.guild_id)
                self.tree.copy_global_to(guild=guild)

            current_hash = self._compute_command_tree_hash(guild=guild)
            if not force and self.storage.get_meta("command_sync_hash") == current_hash:
                logger.info(
                    "スラッシュコマンド定義に変更がないため同期をスキップしました。"
                )
                return []

            max_attempts = 3
            for attempt in range(1, max_attempts + 1):
                try:
                    if guild is not None:
                        synced = await self.tree.sync(guild=guild)
                        logger.info(
                            "サーバー (ID: %s) へ %d 件のスラッシュコマンドを同期しました。",
                            self.config.guild_id,
                            len(synced),
                        )
                    else:
                        synced = await self.tree.sync()
                        logger.info(
                            "グローバルへ %d 件のスラッシュコマンドを同期しました。",
                            len(synced),
                        )
                    self.storage.set_meta("command_sync_hash", current_hash)
                    return synced
                except discord.RateLimited as exc:
                    ra = extract_retry_after(exc)
                    if attempt < max_attempts and (ra is None or ra <= 15.0):
                        delay = min(max(ra if ra is not None else 1.0, 0.25), 15.0)
                        logger.warning(
                            "コマンド同期がレート制限されました (%.2f秒後に再試行 %d/%d): %s",
                            delay,
                            attempt,
                            max_attempts - 1,
                            exc,
                        )
                        await asyncio.sleep(delay)
                        continue
                    logger.error(
                        "スラッシュコマンドの同期がレート制限により失敗しました: %s",
                        exc,
                    )
                    return []
                except discord.Forbidden as exc:
                    logger.error(
                        "スラッシュコマンドの同期に失敗しました: %s"
                        "（DISCORD_GUILD_ID の値、および Bot が対象サーバーに"
                        " applications.commands スコープ付きで招待されているか確認してください）",
                        exc,
                    )
                    return []
                except discord.HTTPException as exc:
                    status = getattr(exc, "status", None)
                    ra = extract_retry_after(exc) if status == 429 else None
                    if (
                        attempt < max_attempts
                        and status is not None
                        and ((status == 429 and (ra is None or ra <= 15.0)) or status >= 500)
                    ):
                        delay = min(max(ra, 0.25), 15.0) if ra is not None else float(attempt)
                        logger.warning(
                            "コマンド同期で一時的な HTTP エラー (status=%s, %.1f秒後に再試行 %d/%d): %s",
                            status,
                            delay,
                            attempt,
                            max_attempts - 1,
                            exc,
                        )
                        await asyncio.sleep(delay)
                        continue
                    logger.error(
                        "スラッシュコマンドの同期に失敗しました: %s"
                        "（DISCORD_GUILD_ID の値、および Bot が対象サーバーに"
                        " applications.commands スコープ付きで招待されているか確認してください）",
                        exc,
                    )
                    return []
                except (aiohttp.ClientError, TimeoutError) as exc:
                    if attempt < max_attempts:
                        delay = float(attempt)
                        logger.warning(
                            "コマンド同期で一時的な通信エラー (%.1f秒後に再試行 %d/%d): %s",
                            delay,
                            attempt,
                            max_attempts - 1,
                            exc,
                        )
                        await asyncio.sleep(delay)
                        continue
                    logger.error(
                        "スラッシュコマンドの同期が通信エラーにより失敗しました: %s",
                        exc,
                    )
                    return []
            return []

    async def setup_hook(self) -> None:
        """起動時初期化フック: 未精算エスクロー返金・拡張読み込み・コマンド同期を行う。"""
        refunded = self.storage.refund_all_game_escrows()
        if refunded:
            logger.warning(
                "前回異常終了時に未精算だったゲーム賭け金エスクロー %d 件を返金しました。",
                len(refunded),
            )
        base_dir = Path(__file__).resolve().parent
        await self.load_extensions_from("yajubot.events", base_dir / "events")
        await self.load_extensions_from("yajubot.cogs", base_dir / "cogs")
        await self.sync_commands()
