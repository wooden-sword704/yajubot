"""Bot 本体・拡張機能（Cog/Event）の自動読み込み・スラッシュコマンド同期を管理するモジュール。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import pkgutil
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.config import BotConfig
from yajubot.ratelimit import MAX_WAITABLE_RETRY_AFTER, extract_retry_after
from yajubot.storage import (
    ProxyStorage,
    is_fun_command_allowed_in_channel,
    is_user_allowed_in_guild,
    set_configured_owner_user_id,
)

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


# コマンド使用チャンネル制限の対象外とするコマンド
# - 代理送信（プロキシ）系
# - 管理パネル（/admin）
# - ルーレット系（/roulette, /admin-roulette）
# - すでに専用チャンネルで限定されているコマンド（/speaker_request）
# - エフェメラル応答のみでチャンネルを汚さないコマンド（/role, /help, /tatsu_migrate）
CHANNEL_RESTRICTION_EXEMPT_COMMANDS: frozenset[str] = frozenset(
    {
        "proxy",
        "say",
        "media",
        "返信先にセット",
        "メッセージを削除",
        "メッセージを編集",
        "admin",
        "roulette",
        "admin-roulette",
        "speaker_request",
        "role",
        "help",
        "tatsu_migrate",
    }
)


def _get_root_command_name(command: object | None) -> str | None:
    if command is None:
        return None
    root_parent = getattr(command, "root_parent", None)
    if root_parent is not None:
        name = getattr(root_parent, "name", None)
        if isinstance(name, str):
            return name
    name = getattr(command, "name", None)
    return name if isinstance(name, str) else None


class YajuCommandTree(app_commands.CommandTree):
    """全スラッシュコマンド共通のエラーハンドリングと権限チェックを備えた CommandTree。"""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if getattr(self.client, "_resetting_storage", False) is True:
            if interaction.type != discord.InteractionType.autocomplete:
                await _send_ephemeral_error(
                    interaction,
                    "現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～",
                )
            return False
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
            if storage is not None:
                root_name = _get_root_command_name(interaction.command)
                if (
                    root_name is not None
                    and root_name not in CHANNEL_RESTRICTION_EXEMPT_COMMANDS
                ):
                    settings = storage.get_guild_settings(interaction.guild_id)
                    if not is_fun_command_allowed_in_channel(
                        settings, interaction.channel
                    ):
                        if interaction.type != discord.InteractionType.autocomplete:
                            if (
                                not settings.fun_command_channels_inverted
                                and settings.fun_command_channel_ids
                            ):
                                preview = ", ".join(
                                    f"<#{cid}>"
                                    for cid in settings.fun_command_channel_ids[:10]
                                )
                                if len(settings.fun_command_channel_ids) > 10:
                                    preview += f" ほか {len(settings.fun_command_channel_ids) - 10} 件"
                                msg = (
                                    "このチャンネルではこのコマンドを使用できないゾ。\n"
                                    f"使用可能チャンネル: {preview}"
                                )
                            else:
                                msg = "このチャンネルではこのコマンドの使用が制限されているゾ。別のチャンネルで使ってくれよな～"
                            await _send_ephemeral_error(interaction, msg)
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
            max_ratelimit_timeout=MAX_WAITABLE_RETRY_AFTER,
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
        self._closing: bool = False
        self._escrow_recovery_task: asyncio.Task[tuple[int, int, int]] | None = None

    async def recover_pending_role_purchase_escrows(
        self, *, min_age_seconds: int = 0
    ) -> tuple[int, int, int]:
        """未精算のロール購入・サブスク加入エスクローを最新メンバー情報と照合して精算する。

        戻り値: (購入確定件数, 返金件数, 次回持ち越し件数)
        """
        if (
            getattr(self.storage, "is_closed", False)
            or getattr(self, "_closing", False) is True
            or getattr(self, "_resetting_storage", False) is True
        ):
            return (0, 0, 0)
        reset_epoch = getattr(self, "_storage_reset_epoch", 0)

        def _should_abort_recovery() -> bool:
            return (
                getattr(self.storage, "is_closed", False) is True
                or getattr(self, "_closing", False) is True
                or getattr(self, "_resetting_storage", False) is True
                or getattr(self, "_storage_reset_epoch", 0) != reset_epoch
            )

        get_pending = getattr(self.storage, "get_pending_role_purchase_escrows", None)
        if not callable(get_pending):
            return (0, 0, 0)
        if min_age_seconds > 0:
            try:
                escrows = get_pending(min_age_seconds=min_age_seconds)
            except TypeError:
                escrows = get_pending()
        else:
            escrows = get_pending()
        if not escrows:
            return (0, 0, 0)

        from yajubot.cogs.roles import (
            _get_privileged_role_ids,
            _get_role_user_lock,
            inspect_self_role,
        )

        get_escrow = getattr(self.storage, "get_game_escrow", None)
        completed = 0
        refunded = 0
        deferred = 0
        for escrow_id, gid, uid, amount, game_type in escrows:
            if _should_abort_recovery():
                break
            parts = str(escrow_id).split(":")
            if len(parts) < 4 or parts[0] not in ("rolebuy", "subbuy"):
                logger.warning(
                    "ロール購入エスクローの ID 形式が不正のため次回に持ち越します (escrow_id=%s)",
                    escrow_id,
                )
                deferred += 1
                continue
            try:
                rid = int(parts[3])
            except ValueError:
                logger.warning(
                    "ロール購入エスクローからロール ID を取得できないため次回に持ち越します (escrow_id=%s)",
                    escrow_id,
                )
                deferred += 1
                continue

            async with _get_role_user_lock(gid, uid):
                if _should_abort_recovery():
                    break
                if callable(get_escrow):
                    current_row = get_escrow(escrow_id)
                    if current_row is None:
                        continue
                    amount = int(current_row[3])
                else:
                    still_pending = {
                        str(r[0]): int(r[3]) for r in get_pending()
                    }
                    if str(escrow_id) not in still_pending:
                        continue
                    amount = still_pending[str(escrow_id)]

                guild = self.get_guild(gid)
                if guild is None or getattr(guild, "unavailable", False) is True:
                    deferred += 1
                    continue

                role = guild.get_role(rid)
                if role is None:
                    self.storage.refund_single_game_escrow(escrow_id, gid, uid, amount)
                    refunded += 1
                    continue

                try:
                    member = await asyncio.wait_for(guild.fetch_member(uid), timeout=15.0)
                except discord.NotFound:
                    if _should_abort_recovery():
                        break
                    self.storage.refund_single_game_escrow(escrow_id, gid, uid, amount)
                    refunded += 1
                    continue
                except (
                    discord.Forbidden,
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                ) as exc:
                    logger.warning(
                        "未精算ロール購入エスクローのメンバー確認に失敗したため次回に持ち越します "
                        "(escrow_id=%s, guild=%s, user=%s): %s",
                        escrow_id,
                        gid,
                        uid,
                        exc,
                    )
                    deferred += 1
                    continue

                if _should_abort_recovery():
                    break
                if callable(get_escrow) and get_escrow(escrow_id) is None:
                    continue

                has_role = any(r.id == rid for r in member.roles)
                if not has_role:
                    if (
                        game_type == "role_purchase"
                        and rid not in self.storage.get_user_purchased_roles(gid, uid)
                        and rid in self.storage.get_user_toggleable_roles(gid, uid)
                    ):
                        self.storage.remove_user_toggleable_roles(gid, uid, [rid])
                    self.storage.refund_single_game_escrow(escrow_id, gid, uid, amount)
                    refunded += 1
                    continue

                settings = self.storage.get_guild_settings(gid)
                privileged_ids = _get_privileged_role_ids(settings)
                latest_role = guild.get_role(rid)

                if game_type == "role_purchase":
                    # 既に買い切り購入済みの場合は重複課金エスクローとして返金する
                    if rid in self.storage.get_user_purchased_roles(gid, uid):
                        self.storage.refund_single_game_escrow(
                            escrow_id, gid, uid, amount
                        )
                        refunded += 1
                        continue
                    prices = self.storage.get_self_role_purchase_prices(gid)
                    is_dangerous = (
                        latest_role is None
                        or rid in privileged_ids
                        or inspect_self_role(latest_role, guild=guild).is_blocked
                    )
                    is_invalid = (
                        is_dangerous
                        or rid not in settings.self_assignable_role_ids
                        or prices.get(rid, 0) <= 0
                    )
                    active_subs = self.storage.get_user_subscriptions(gid, uid)
                    if is_invalid:
                        if latest_role is None or (rid in active_subs and not is_dangerous):
                            # 買い切り販売停止・価格0化のみでサブスク契約中のロールは剥奪せず返金のみ行う
                            self.storage.refund_single_game_escrow(
                                escrow_id, gid, uid, amount
                            )
                            refunded += 1
                            continue
                        if _should_abort_recovery():
                            break
                        if callable(get_escrow) and get_escrow(escrow_id) is None:
                            continue
                        try:
                            await asyncio.wait_for(
                                member.remove_roles(
                                    latest_role,
                                    reason="未精算買い切りロール購入の安全性再検証による巻き戻し",
                                ),
                                timeout=15.0,
                            )
                        except (
                            discord.Forbidden,
                            discord.HTTPException,
                            discord.RateLimited,
                            aiohttp.ClientError,
                            TimeoutError,
                        ) as exc:
                            logger.error(
                                "未精算買い切りロール購入の不適合ロール巻き戻しに失敗したため、"
                                "エスクローを保持し管理者確認対象とします "
                                "(escrow_id=%s, guild=%s, user=%s, role=%s): %s",
                                escrow_id,
                                gid,
                                uid,
                                rid,
                                exc,
                            )
                            deferred += 1
                            continue
                        if _should_abort_recovery():
                            break
                        self.storage.refund_single_game_escrow(
                            escrow_id, gid, uid, amount
                        )
                        refunded += 1
                        continue

                    self.storage.complete_one_time_role_purchase(
                        gid,
                        uid,
                        rid,
                        price_paid=amount,
                        unsubscribe_sub=(rid in active_subs),
                        escrow_id=escrow_id,
                    )
                    completed += 1
                elif game_type == "sub_purchase":
                    # 既にサブスク契約済みまたは買い切り購入済みの場合は重複課金エスクローとして返金する
                    if (
                        rid in self.storage.get_user_subscriptions(gid, uid)
                        or rid in self.storage.get_user_purchased_roles(gid, uid)
                    ):
                        self.storage.refund_single_game_escrow(
                            escrow_id, gid, uid, amount
                        )
                        refunded += 1
                        continue
                    plans = self.storage.get_sub_role_plans(gid)
                    plan_cost = plans.get(rid)
                    is_dangerous = (
                        latest_role is None
                        or rid in privileged_ids
                        or inspect_self_role(latest_role, guild=guild).is_blocked
                    )
                    is_invalid = (
                        is_dangerous
                        or plan_cost is None
                        or plan_cost <= 0
                    )
                    if is_invalid:
                        purchased_ids = self.storage.get_user_purchased_roles(gid, uid)
                        if latest_role is None or (not is_dangerous and rid in purchased_ids):
                            self.storage.refund_single_game_escrow(
                                escrow_id, gid, uid, amount
                            )
                            refunded += 1
                            continue
                        if _should_abort_recovery():
                            break
                        if callable(get_escrow) and get_escrow(escrow_id) is None:
                            continue
                        try:
                            await asyncio.wait_for(
                                member.remove_roles(
                                    latest_role,
                                    reason="未精算サブスクロール購入の安全性再検証による巻き戻し",
                                ),
                                timeout=15.0,
                            )
                        except (
                            discord.Forbidden,
                            discord.HTTPException,
                            discord.RateLimited,
                            aiohttp.ClientError,
                            TimeoutError,
                        ) as exc:
                            logger.error(
                                "未精算サブスクロール購入の不適合ロール巻き戻しに失敗したため、"
                                "エスクローを保持して次回再試行・管理者確認対象とします "
                                "(escrow_id=%s, guild=%s, user=%s, role=%s): %s",
                                escrow_id,
                                gid,
                                uid,
                                rid,
                                exc,
                            )
                            deferred += 1
                            continue
                        if _should_abort_recovery():
                            break
                        self.storage.refund_single_game_escrow(
                            escrow_id, gid, uid, amount
                        )
                        refunded += 1
                        continue

                    next_ts = int(time.time()) + 7 * 24 * 60 * 60
                    self.storage.complete_sub_role_purchase(
                        gid,
                        uid,
                        rid,
                        next_ts,
                        escrow_id=escrow_id,
                        refund_amount=0,
                        price_paid=amount,
                    )
                    completed += 1
                else:
                    deferred += 1

        logger.info(
            "未精算ロール購入エスクローのリカバリを完了しました (確定=%d, 返金=%d, 持ち越し=%d)",
            completed,
            refunded,
            deferred,
        )
        return (completed, refunded, deferred)

    async def close(self) -> None:
        self._closing = True
        try:
            try:
                debug_console = getattr(self, "debug_console", None)
                if debug_console is not None:
                    wait_fn = getattr(debug_console, "wait_closed", None) or getattr(
                        debug_console, "close", None
                    )
                    if callable(wait_fn):
                        res = wait_fn()
                        if asyncio.iscoroutine(res):
                            await asyncio.wait_for(res, timeout=7.0)
            except Exception:
                logger.debug("デバッグコンソールの終了待機中にエラーが発生しました。", exc_info=True)
            try:
                if (
                    self._escrow_recovery_task is not None
                    and not self._escrow_recovery_task.done()
                ):
                    self._escrow_recovery_task.cancel()
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(
                                self._escrow_recovery_task, return_exceptions=True
                            ),
                            timeout=5.0,
                        )
                    except TimeoutError:
                        logger.warning("エスクローリカバリタスクの終了待機がタイムアウトしました。")
            except Exception:
                pass
            try:
                from yajubot.cogs.admin import _ADMIN_BACKGROUND_TASKS
                pending = [t for t in list(_ADMIN_BACKGROUND_TASKS) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True),
                            timeout=5.0,
                        )
                    except TimeoutError:
                        logger.warning("管理用バックグラウンドタスクの終了待機がタイムアウトしました。")
                _ADMIN_BACKGROUND_TASKS.clear()
            except Exception:
                pass
            try:
                from yajubot.cogs.tadocoin import _ACTIVE_TATSU_MIGRATION_TASKS
                tatsu_tasks = [t for t in list(_ACTIVE_TATSU_MIGRATION_TASKS) if not t.done()]
                if tatsu_tasks:
                    _, pending_tatsu = await asyncio.wait(tatsu_tasks, timeout=25.0)
                    if pending_tatsu:
                        logger.warning("Tatsu ポイント移行処理の完了待機（HTTP クローズ前）がタイムアウトしました。")
            except Exception:
                pass
            await super().close()
        finally:
            try:
                from yajubot.cogs.tadocoin import _ACTIVE_TATSU_MIGRATION_TASKS
                tatsu_tasks = [t for t in list(_ACTIVE_TATSU_MIGRATION_TASKS) if not t.done()]
                if tatsu_tasks:
                    _, pending_tatsu = await asyncio.wait(tatsu_tasks, timeout=5.0)
                    if pending_tatsu:
                        logger.warning("Tatsu ポイント移行処理の完了待機（ストレージクローズ前）がタイムアウトしました。")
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
                        synced = await asyncio.wait_for(
                            self.tree.sync(guild=guild), timeout=30.0
                        )
                        logger.info(
                            "サーバー (ID: %s) へ %d 件のスラッシュコマンドを同期しました。",
                            self.config.guild_id,
                            len(synced),
                        )
                    else:
                        synced = await asyncio.wait_for(
                            self.tree.sync(), timeout=30.0
                        )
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
