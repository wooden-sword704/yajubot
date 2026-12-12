"""DISBOARD (/bump) および Dissoku (/up) の実行を検知してリマインダー通知を送る Cog。"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import datetime, timezone
from typing import Literal

import aiohttp
import discord
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.ratelimit import retry_on_ratelimit, safe_discord_call
from yajubot.storage import BumpNotifySettings, BumpReminderRecord

logger = logging.getLogger(__name__)

CommandType = Literal["bump", "up", "dicoall", "dcafe"]
REMINDER_RETRY_MAX_AGE_SECONDS = 3600.0

_FAILURE_PATTERN = re.compile(
    r"まだアップできません|まだ実行できません|アップに失敗|失敗しました|間隔をあけてください"
    r"|please\s+wait|wait\s+another|before\s+you\s+can\s+bump|cooldown",
    re.IGNORECASE,
)

_BUMP_SUCCESS_PATTERN = re.compile(
    r"表示順をアップしたよ"
    r"|bump\s+(?:done|success(?:ful)?|完了|成功)"
    r"|(?:success(?:ful)?|done|完了|成功)\s+bump"
    r"|bump.{0,40}ありがとう"
    r"|サーバーを\s*bump",
    re.IGNORECASE,
)

_UP_SUCCESS_PATTERN = re.compile(
    r"をアップしたよ"
    r"|(?:サーバーを)?(?:アップ|up)\s*(?:しました|完了|成功)"
    r"|表示順位を上げました"
    r"|up\s+(?:done|success(?:ful)?|完了|成功)"
    r"|(?:success(?:ful)?|done|完了|成功)\s+up",
    re.IGNORECASE,
)

_DICOALL_SUCCESS_PATTERN = re.compile(
    r"サーバーがリストの最上段に更新されました"
    r"|(?:サーバーを)?(?:アップ|up)\s*(?:しました|完了|成功)"
    r"|表示順位を?(?:上げ|アップ)"
    r"|dicoall\s+(?:done|success(?:ful)?|完了|成功)"
    r"|up\s+(?:done|success(?:ful)?|完了|成功)",
    re.IGNORECASE,
)

_DCAFE_SUCCESS_PATTERN = re.compile(
    r"サーバーの表示順位を上げました"
    r"|(?:サーバーを)?(?:アップ|up|bump)\s*(?:しました|完了|成功)"
    r"|表示順(?:位)?を?(?:アップ|上げ)"
    r"|dcafe\s+(?:done|success(?:ful)?|完了|成功)"
    r"|(?:up|bump)\s+(?:done|success(?:ful)?|完了|成功)",
    re.IGNORECASE,
)

_SUCCESS_PATTERNS: dict[str, re.Pattern[str]] = {
    "bump": _BUMP_SUCCESS_PATTERN,
    "up": _UP_SUCCESS_PATTERN,
    "dicoall": _DICOALL_SUCCESS_PATTERN,
    "dcafe": _DCAFE_SUCCESS_PATTERN,
}

_STRICT_METADATA_FALLBACK_PATTERNS: dict[str, re.Pattern[str]] = {
    "bump": re.compile(
        r"(?:disboard.*(?:表示順をアップしたよ|bump\s+done)|bump\s+done.*disboard)",
        re.IGNORECASE | re.DOTALL,
    ),
    "up": re.compile(
        r"(?:command:\s*/up|ディス速|dissoku).*(?:をアップしたよ|表示順位を上げました|アップしました)",
        re.IGNORECASE | re.DOTALL,
    ),
    "dicoall": re.compile(r"サーバーがリストの最上段に更新されました", re.IGNORECASE),
    "dcafe": re.compile(
        r"(?:discord\s*cafe|discordcafe).*サーバーの表示順位を上げました",
        re.IGNORECASE | re.DOTALL,
    ),
}

_DEFAULT_COMMAND_IDS: dict[str, int] = {
    "bump": 947088344167366698,
    "up": 1363739182672904354,
    "dicoall": 935190259111706754,
    "dcafe": 980136954169536525,
}

_COMMAND_LABELS: dict[str, dict[str, str]] = {
    "bump": {
        "title": "DISBOARD (/bump)",
        "command": "/bump",
        "message": "**DISBOARDのBUMP気持ちよくinしてくださぁい？**\n`/bump` で愛のパワーをください！",
    },
    "up": {
        "title": "ディス速 (/up)",
        "command": "/up",
        "message": "**ディス速のUP気持ちよくinしてくださぁい？**\n`/up` で愛のパワーをください！",
    },
    "dicoall": {
        "title": "Dicoall (/up)",
        "command": "/up",
        "message": "**DicoallのUP気持ちよくinしてくださぁい？**\n`/up` で愛のパワーをください！",
    },
    "dcafe": {
        "title": "Dcafe (/up)",
        "command": "/up",
        "message": "**DcafeのUP気持ちよくinしてくださぁい？**\n`/up` で愛のパワーをください！",
    },
}


def extract_message_response_text(message: discord.Message) -> str:
    """メッセージ本文および Embed 内のテキストを結合して小文字化する。"""
    parts: list[str] = []
    if message.content:
        parts.append(message.content)
    for embed in message.embeds:
        if embed.title:
            parts.append(embed.title)
        if embed.description:
            parts.append(embed.description)
        for field in embed.fields:
            if field.name:
                parts.append(field.name)
            if field.value:
                parts.append(field.value)
        footer = getattr(embed, "footer", None)
        footer_text = getattr(footer, "text", None) if footer is not None else None
        if footer_text:
            parts.append(footer_text)
    return " ".join(parts).lower()


def _is_command_enabled(settings: BumpNotifySettings, command_type: str) -> bool:
    """設定上そのコマンド種別の通知が有効かどうかを返す。"""
    enabled_map = {
        "bump": settings.bump_enabled,
        "up": settings.up_enabled,
        "dicoall": settings.dicoall_enabled,
        "dcafe": settings.dcafe_enabled,
    }
    return enabled_map.get(command_type, False)


def is_command_success_text(command_type: CommandType, response_text: str) -> bool:
    """Bot の返信テキストが Bump/Up 成功メッセージかどうかを判定する。"""
    if not response_text:
        return False
    if _FAILURE_PATTERN.search(response_text):
        return False
    pattern = _SUCCESS_PATTERNS.get(command_type)
    if pattern is None:
        return False
    return bool(pattern.search(response_text))


def _matches_command_name(
    command_type: CommandType,
    raw_name: str | None,
    *,
    response_text: str = "",
) -> bool:
    """アプリコマンド名が対象コマンド（bump / up）に一致するか判定する。"""
    if not raw_name or not raw_name.strip():
        # interaction_metadata のみでコマンド名が省略される場合は、
        # サービス固有の厳格なシグネチャに一致するときのみ許容し誤検知を防ぐ。
        strict_pattern = _STRICT_METADATA_FALLBACK_PATTERNS.get(command_type)
        if strict_pattern is None or not response_text:
            return False
        return bool(strict_pattern.search(response_text))
    name = raw_name.strip().lower()
    if command_type == "bump":
        return name == "bump" or name.endswith(" bump")
    return name in ("up", "dissoku up", "dissoku") or name.endswith(" up")


def detect_bump_or_up_command(
    message: discord.Message,
    settings: BumpNotifySettings,
) -> tuple[CommandType, int] | None:
    """メッセージが対象の Bump/Up 成功返信であれば `(command_type, user_id)` を返す。"""
    if message.guild is None:
        return None

    author_id = getattr(message.author, "id", None)
    if author_id == settings.bump_bot_id:
        command_type: CommandType = "bump"
    elif author_id == settings.up_bot_id:
        command_type = "up"
    elif author_id == settings.dicoall_bot_id:
        command_type = "dicoall"
    elif author_id == settings.dcafe_bot_id:
        command_type = "dcafe"
    else:
        return None

    if not _is_command_enabled(settings, command_type):
        return None

    interaction = getattr(message, "interaction", None)
    metadata = getattr(message, "interaction_metadata", None)
    if interaction is None and metadata is None:
        return None

    if metadata is not None:
        meta_type = getattr(metadata, "type", None)
        if meta_type is not None and meta_type != discord.InteractionType.application_command:
            return None

    response_text = extract_message_response_text(message)
    if not is_command_success_text(command_type, response_text):
        logger.debug(
            "%s 成功メッセージを確認できませんでした (guild=%s): %s",
            command_type.upper(),
            message.guild.id,
            response_text,
        )
        return None

    raw_name = getattr(interaction, "name", None) or getattr(metadata, "name", None)
    if not _matches_command_name(command_type, raw_name, response_text=response_text):
        return None

    user = getattr(metadata, "user", None) or getattr(interaction, "user", None)
    user_id = int(getattr(user, "id", 0) or 0)
    return command_type, user_id


class BumpNotifyCog(commands.Cog):
    """DISBOARD (/bump) と Dissoku (/up) の通知リマインダーを提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self._tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._processed_message_ids: deque[int] = deque(maxlen=500)
        self._command_ids: dict[tuple[int, str], int] = {}
        self._restored: bool = False

    def _format_command_mention(self, guild_id: int, command_type: str) -> str:
        """クリックでコマンド入力欄へ飛ぶスラッシュコマンドリンクを返す。"""
        cmd_name = "bump" if command_type == "bump" else "up"
        cmd_id = self._command_ids.get((guild_id, command_type)) or _DEFAULT_COMMAND_IDS.get(
            command_type
        )
        if cmd_id:
            return f"</{cmd_name}:{cmd_id}>"
        return f"`/{cmd_name}`"

    async def cog_load(self) -> None:
        if self.bot.is_ready():
            self.restore_reminders()

    async def cog_unload(self) -> None:
        tasks_to_cancel: list[asyncio.Task[None]] = []
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
                tasks_to_cancel.append(task)
        self._tasks.clear()
        if tasks_to_cancel:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_cancel, return_exceptions=True),
                    timeout=3.0,
                )
            except TimeoutError:
                logger.warning("BumpNotifyCog のバックグラウンドタスク停止がタイムアウトしました。")

    def restore_reminders(self) -> int:
        """永続化されているリマインダーを復元してタスクを再スケジュールする。"""
        reminders = self.bot.storage.list_bump_reminders()
        now_ts = time.time()
        overdue_index = 0
        for reminder in reminders:
            if reminder.notify_at <= now_ts:
                # 長時間オフライン後の再起動バーストを防ぐため期限切れ通知を少しずつずらす
                stagger = overdue_index * 1.5
                overdue_index += 1
            else:
                stagger = 0.0
            self._schedule_task(reminder, min_delay=stagger)
        self._restored = True
        if reminders:
            logger.info("Bump/Up リマインダーを %d 件復元しました。", len(reminders))
        return len(reminders)

    def _cancel_reminder(self, guild_id: int, command_type: str) -> None:
        key = (guild_id, command_type)
        existing = self._tasks.pop(key, None)
        if existing is not None and not existing.done():
            existing.cancel()
        self.bot.storage.delete_bump_reminder(guild_id, command_type)

    def _schedule_task(
        self,
        reminder: BumpReminderRecord,
        *,
        min_delay: float = 0.0,
        retry_deadline: float | None = None,
    ) -> None:
        key = (reminder.guild_id, reminder.command_type)
        existing = self._tasks.pop(key, None)
        if (
            existing is not None
            and not existing.done()
            and existing is not asyncio.current_task()
        ):
            existing.cancel()

        task = asyncio.create_task(
            self._run_reminder(
                reminder, min_delay=min_delay, retry_deadline=retry_deadline
            ),
            name=f"bump-notify-{reminder.guild_id}-{reminder.command_type}",
        )
        self._tasks[key] = task

    async def _run_reminder(
        self,
        reminder: BumpReminderRecord,
        *,
        min_delay: float = 0.0,
        retry_deadline: float | None = None,
    ) -> None:
        key = (reminder.guild_id, reminder.command_type)
        sent_ok = False
        effective_deadline = (
            retry_deadline
            if retry_deadline is not None
            else (reminder.notify_at + REMINDER_RETRY_MAX_AGE_SECONDS)
        )
        try:
            if min_delay > 0:
                await asyncio.sleep(min_delay)

            # 壁時計のズレやスリープによる早発火を防ぐため、一定間隔ごとに残り時間を再計算する
            while True:
                remaining = reminder.notify_at - time.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(remaining, 60.0))

            latest = self.bot.storage.get_bump_reminder(
                reminder.guild_id, reminder.command_type
            )
            if latest is None or abs(latest.notify_at - reminder.notify_at) > 1e-6:
                return

            settings = self.bot.storage.get_bump_notify_settings(reminder.guild_id)
            if not _is_command_enabled(settings, reminder.command_type):
                self.bot.storage.delete_bump_reminder(
                    reminder.guild_id, reminder.command_type
                )
                return

            target_channel_id = settings.channel_id or latest.channel_id
            effective_reminder = (
                latest
                if target_channel_id == latest.channel_id
                else BumpReminderRecord(
                    guild_id=latest.guild_id,
                    command_type=latest.command_type,
                    channel_id=target_channel_id,
                    user_id=latest.user_id,
                    notify_at=latest.notify_at,
                    created_at=latest.created_at,
                )
            )

            sent_ok = await self._send_notification(effective_reminder)
            if sent_ok:
                self.bot.storage.delete_bump_reminder(
                    reminder.guild_id,
                    reminder.command_type,
                    expected_notify_at=reminder.notify_at,
                )
            else:
                latest_after = self.bot.storage.get_bump_reminder(
                    reminder.guild_id, reminder.command_type
                )
                if (
                    latest_after is not None
                    and abs(latest_after.notify_at - reminder.notify_at) <= 1e-6
                ):
                    delay_map = {
                        "bump": settings.bump_delay_minutes,
                        "up": settings.up_delay_minutes,
                        "dicoall": settings.dicoall_delay_minutes,
                        "dcafe": settings.dcafe_delay_minutes,
                    }
                    delay_minutes = delay_map.get(
                        reminder.command_type, settings.up_delay_minutes
                    )
                    if effective_reminder.created_at > 0:
                        base_notify_at = min(
                            effective_reminder.notify_at,
                            effective_reminder.created_at + delay_minutes * 60,
                        )
                    else:
                        base_notify_at = effective_reminder.notify_at
                    computed_deadline = base_notify_at + REMINDER_RETRY_MAX_AGE_SECONDS
                    effective_deadline = (
                        min(retry_deadline, computed_deadline)
                        if retry_deadline is not None
                        else computed_deadline
                    )
                    if time.time() > effective_deadline:
                        logger.warning(
                            "Bump/Up リマインダー通知の再試行期限を超過したため打ち切ります (guild=%s, type=%s)",
                            reminder.guild_id,
                            reminder.command_type,
                        )
                        self.bot.storage.delete_bump_reminder(
                            reminder.guild_id,
                            reminder.command_type,
                            expected_notify_at=reminder.notify_at,
                        )
                    else:
                        logger.warning(
                            "Bump/Up リマインダー通知の送信に失敗したため60秒後に再試行します (guild=%s, type=%s)",
                            reminder.guild_id,
                            reminder.command_type,
                        )
                        retry_reminder = self.bot.storage.upsert_bump_reminder(
                            reminder.guild_id,
                            reminder.command_type,
                            effective_reminder.channel_id,
                            effective_reminder.user_id,
                            time.time() + 60.0,
                            created_at=effective_reminder.created_at,
                        )
                        self._schedule_task(
                            retry_reminder, retry_deadline=effective_deadline
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Bump/Up リマインダー送信中にエラーが発生しました (guild=%s, type=%s)",
                reminder.guild_id,
                reminder.command_type,
            )
            if (
                not sent_ok
                and not self.bot.is_closed()
                and not getattr(self.bot.storage, "is_closed", False)
                and time.time() >= effective_deadline
            ):
                try:
                    self.bot.storage.delete_bump_reminder(
                        reminder.guild_id,
                        reminder.command_type,
                        expected_notify_at=reminder.notify_at,
                    )
                except Exception:
                    pass
            elif (
                not sent_ok
                and not self.bot.is_closed()
                and not getattr(self.bot.storage, "is_closed", False)
                and time.time() < effective_deadline
            ):
                try:
                    latest_err = self.bot.storage.get_bump_reminder(
                        reminder.guild_id, reminder.command_type
                    )
                    settings_err = self.bot.storage.get_bump_notify_settings(
                        reminder.guild_id
                    )
                    if (
                        latest_err is not None
                        and abs(latest_err.notify_at - reminder.notify_at) <= 1e-6
                        and _is_command_enabled(settings_err, reminder.command_type)
                    ):
                        target_ch_id = settings_err.channel_id or latest_err.channel_id
                        retry_reminder = self.bot.storage.upsert_bump_reminder(
                            reminder.guild_id,
                            reminder.command_type,
                            target_ch_id,
                            latest_err.user_id,
                            time.time() + 60.0,
                            created_at=latest_err.created_at,
                        )
                        self._schedule_task(
                            retry_reminder, retry_deadline=effective_deadline
                        )
                except Exception:
                    logger.warning(
                        "Bump/Up リマインダー例外後の再スケジュールに失敗しました (guild=%s, type=%s)",
                        reminder.guild_id,
                        reminder.command_type,
                        exc_info=True,
                    )
        finally:
            if self._tasks.get(key) is asyncio.current_task():
                self._tasks.pop(key, None)

    async def _send_notification(self, reminder: BumpReminderRecord) -> bool:
        channel = self.bot.get_channel(reminder.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(reminder.channel_id)
            except (discord.NotFound, discord.Forbidden):
                return True
            except discord.HTTPException as exc:
                if 400 <= getattr(exc, "status", 0) < 500 and getattr(exc, "status", 0) != 429:
                    return True
                return False
            except (discord.RateLimited, aiohttp.ClientError, TimeoutError):
                return False

        if not hasattr(channel, "send"):
            return True
        ch_guild = getattr(channel, "guild", None)
        actual_gid = getattr(ch_guild, "id", None)
        if ch_guild is None or (isinstance(actual_gid, int) and actual_gid != reminder.guild_id):
            logger.warning(
                "Bump/Up リマインダー通知先チャンネルのギルドが一致しないため破棄します "
                "(expected_guild=%s, actual_guild=%s, channel=%s)",
                reminder.guild_id,
                getattr(ch_guild, "id", None),
                reminder.channel_id,
            )
            return True

        settings = self.bot.storage.get_bump_notify_settings(reminder.guild_id)
        label = _COMMAND_LABELS.get(
            reminder.command_type,
            {
                "title": reminder.command_type.upper(),
                "command": f"/{reminder.command_type}",
                "message": f"🔔 **{reminder.command_type.upper()} 気持ちよくinしてくださぁい？**",
            },
        )
        if settings.role_id is not None:
            mention = f"<@&{settings.role_id}>"
            allowed_mentions = discord.AllowedMentions(
                everyone=False,
                roles=[discord.Object(id=settings.role_id)],
                users=False,
            )
        elif reminder.user_id:
            mention = f"<@{reminder.user_id}>"
            allowed_mentions = discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=[discord.Object(id=reminder.user_id)],
            )
        else:
            mention = None
            allowed_mentions = discord.AllowedMentions.none()

        cmd_mention = self._format_command_mention(reminder.guild_id, reminder.command_type)
        raw_message = label["message"].replace(f"`{label.get('command', '')}`", cmd_mention)
        experimental_note = (
            "-# この機能は十分にテストしきれていない実験的機能ゾ。"
            "もしバグや不具合を見つけたら、運営に報告しちくり～"
        )
        embed = discord.Embed(
            title="bumpしてみろよみろよ！",
            description=f"{raw_message}\n\n{experimental_note}",
            color=discord.Color.green(),
        )
        try:
            await retry_on_ratelimit(
                lambda: channel.send(  # type: ignore[union-attr]
                    content=mention,
                    embed=embed,
                    allowed_mentions=allowed_mentions,
                ),
                context="bump_notify.send_notification",
                retry_network_errors=False,
            )
        except (discord.Forbidden, discord.NotFound) as exc:
            logger.warning(
                "Bump/Up リマインダー通知の送信権限不足またはチャンネル消失のため再試行を打ち切ります "
                "(guild=%s, channel=%s, type=%s): %s",
                reminder.guild_id,
                reminder.channel_id,
                reminder.command_type,
                exc,
            )
            return True
        except discord.HTTPException as exc:
            status = getattr(exc, "status", 0)
            if 400 <= status < 500 and status != 429:
                logger.warning(
                    "Bump/Up リマインダー通知の送信が恒久エラー（HTTP %s）のため再試行を打ち切ります "
                    "(guild=%s, channel=%s, type=%s): %s",
                    status,
                    reminder.guild_id,
                    reminder.channel_id,
                    reminder.command_type,
                    exc,
                )
                return True
            logger.warning(
                "Bump/Up リマインダー通知の送信に一時失敗しました (guild=%s, type=%s): %s",
                reminder.guild_id,
                reminder.command_type,
                exc,
            )
            return False
        except (
            discord.RateLimited,
            aiohttp.ClientError,
            TimeoutError,
        ) as exc:
            logger.warning(
                "Bump/Up リマインダー通知の送信に一時失敗しました (guild=%s, type=%s): %s",
                reminder.guild_id,
                reminder.command_type,
                exc,
            )
            return False

        self.bot.storage.record_bump_notified_at(
            reminder.guild_id,
            reminder.command_type,
            time.time(),
        )
        return True

    async def _handle_bot_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        # 一般ユーザーのメッセージは即除外し、高トラフィック時の負荷を抑える
        if not getattr(message.author, "bot", False):
            return
        if message.id in self._processed_message_ids:
            return
        created_at = getattr(message, "created_at", None)
        if isinstance(created_at, datetime):
            created_utc = (
                created_at.replace(tzinfo=timezone.utc)
                if created_at.tzinfo is None
                else created_at.astimezone(timezone.utc)
            )
            if (datetime.now(timezone.utc) - created_utc).total_seconds() > 300:
                return

        settings = self.bot.storage.get_bump_notify_settings(message.guild.id)
        detected = detect_bump_or_up_command(message, settings)
        if detected is None:
            return

        command_type, user_id = detected
        self._processed_message_ids.append(message.id)

        meta = getattr(message, "interaction_metadata", None)
        inter = getattr(message, "interaction", None)
        detected_cmd_id = getattr(meta, "command_id", None) or getattr(inter, "command_id", None)
        if isinstance(detected_cmd_id, int) and detected_cmd_id > 0:
            self._command_ids[(message.guild.id, command_type)] = detected_cmd_id

        delay_map = {
            "bump": settings.bump_delay_minutes,
            "up": settings.up_delay_minutes,
            "dicoall": settings.dicoall_delay_minutes,
            "dcafe": settings.dcafe_delay_minutes,
        }
        delay_minutes = delay_map.get(command_type, settings.up_delay_minutes)
        target_channel_id = settings.channel_id or message.channel.id
        now_ts = time.time()
        notify_at = now_ts + delay_minutes * 60

        reminder = self.bot.storage.upsert_bump_reminder(
            guild_id=message.guild.id,
            command_type=command_type,
            channel_id=target_channel_id,
            user_id=user_id,
            notify_at=notify_at,
            created_at=now_ts,
        )
        self._schedule_task(reminder)

        # 通知から30秒以内の発火なら Bump RTA として記録
        rta_seconds: float | None = None
        is_new_best = False
        notified_at = self.bot.storage.consume_bump_notified_at(
            message.guild.id, command_type
        )
        if notified_at is not None and user_id > 0:
            elapsed = now_ts - notified_at
            if 0.0 <= elapsed <= 30.0:
                rta_seconds = elapsed
                is_new_best, _ = self.bot.storage.record_bump_rta(
                    message.guild.id, user_id, command_type, rta_seconds
                )

        # 感謝メッセージ送信
        cmd_upper = "BUMP" if command_type == "bump" else "UP"
        actor: discord.abc.User | None = (
            message.guild.get_member(user_id) if user_id > 0 else None
        )
        if actor is None and user_id > 0:
            meta = getattr(message, "interaction_metadata", None)
            inter = getattr(message, "interaction", None)
            actor = getattr(meta, "user", None) or getattr(inter, "user", None)
        if actor is None and user_id > 0:
            try:
                actor = await message.guild.fetch_member(user_id)
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                try:
                    actor = await self.bot.fetch_user(user_id)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    actor = None

        user_name = actor.display_name if actor is not None else "Unknown User"
        mention_text = f"<@{user_id}>" if user_id > 0 else None
        allowed_mentions = (
            discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=[discord.Object(id=user_id)],
            )
            if user_id > 0
            else discord.AllowedMentions.none()
        )

        thanks_embed = discord.Embed(
            title=f"{user_name}くん、\n{cmd_upper}ありがとナス！",
            description="野獣邸がさらに成長するゾ～",
            color=discord.Color.blurple(),
        )
        if actor is not None:
            thanks_embed.set_thumbnail(url=actor.display_avatar.url)

        if rta_seconds is not None:
            rta_text = (
                "＿人人人人人人人＿\n"
                f"＞　**{rta_seconds:.6f}秒**　＜\n"
                "￣^Y^Y^Y^Y^Y^Y￣"
            )
            if is_new_best:
                rta_text += "\n🎉 **自己ベスト更新！**"
            thanks_embed.add_field(
                name=f"{cmd_upper} RTA が行われたゾ！",
                value=rta_text,
                inline=False,
            )

        thanks_embed.add_field(
            name="次の通知時間",
            value=f"<t:{int(notify_at)}:R>",
            inline=False,
        )
        thanks_embed.add_field(
            name="\u200b",
            value=(
                "-# この機能は十分にテストしきれていない実験的機能ゾ。"
                "もしバグや不具合を見つけたら、運営に報告しちくり～"
            ),
            inline=False,
        )

        if hasattr(message.channel, "send"):
            await safe_discord_call(
                lambda: message.channel.send(  # type: ignore[union-attr]
                    content=mention_text,
                    embed=thanks_embed,
                    allowed_mentions=allowed_mentions,
                ),
                context="bump_notify.send_thanks",
                retry_network_errors=False,
            )
        logger.info(
            "%s 検知: guild=%s user=%s channel=%s delay=%d分",
            command_type.upper(),
            message.guild.id,
            user_id,
            target_channel_id,
            delay_minutes,
        )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self._restored:
            self.restore_reminders()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        await self._handle_bot_message(message)

    @commands.Cog.listener()
    async def on_message_edit(
        self, _before: discord.Message, after: discord.Message
    ) -> None:
        await self._handle_bot_message(after)


async def setup(bot: YajuBot) -> None:
    """BumpNotifyCog を Bot に登録する。"""
    await bot.add_cog(BumpNotifyCog(bot))
