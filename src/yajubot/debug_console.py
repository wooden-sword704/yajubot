"""プロセスコンソール上で動作する CUI デバッグコンソール（矢印キー / Enter / Esc 操作）。"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import aiohttp
import discord

from yajubot.bot import YajuBot
from yajubot.cogs.binjou import BINJOU_MESSAGES
from yajubot.cogs.tadocoin import process_sub_role_billing
from yajubot.logging_setup import STDOUT_LOCK
from yajubot.omikuji_data import OMIKUJI_TIERS

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MenuItem:
    """CUI メニューの1項目。"""

    label: str
    action: Callable[[], str] | None = None
    submenu_id: str | None = None


def _enable_windows_ansi() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _read_key(stop_event: threading.Event) -> str | None:
    """1キー入力を読み取り、正規化したキー名を返す。"""
    if sys.platform == "win32":
        import msvcrt

        while not stop_event.is_set():
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    ch2 = msvcrt.getwch()
                    return {
                        "H": "UP",
                        "P": "DOWN",
                        "K": "LEFT",
                        "M": "RIGHT",
                    }.get(ch2, "")
                if ch == "\x03":
                    return "CTRL_C"
                if ch in ("\r", "\n"):
                    return "ENTER"
                if ch == "\x1b":
                    return "ESC"
                if ch in ("k", "w"):
                    return "UP"
                if ch in ("j", "s"):
                    return "DOWN"
                return ""
            time.sleep(0.05)
        return None

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        # 出力フラグ (oflag) は元の設定を保持し、並行ログ出力の改行崩れを防ぐ
        raw_settings = termios.tcgetattr(fd)
        raw_settings[1] = old_settings[1]
        termios.tcsetattr(fd, termios.TCSANOW, raw_settings)
        while not stop_event.is_set():
            r, _, _ = select.select([fd], [], [], 0.1)
            if not r:
                continue
            raw_b = os.read(fd, 1)
            if not raw_b:
                return None
            ch = raw_b.decode("utf-8", errors="ignore")
            if ch == "\x1b":
                r2, _, _ = select.select([fd], [], [], 0.1)
                if not r2:
                    return "ESC"
                raw_b2 = os.read(fd, 1)
                if not raw_b2:
                    return None
                ch2 = raw_b2.decode("utf-8", errors="ignore")
                if ch2 in ("[", "O"):
                    r3, _, _ = select.select([fd], [], [], 0.05)
                    if not r3:
                        return "ESC"
                    raw_b3 = os.read(fd, 1)
                    if not raw_b3:
                        return None
                    ch3 = raw_b3.decode("utf-8", errors="ignore")
                    return {
                        "A": "UP",
                        "B": "DOWN",
                        "C": "RIGHT",
                        "D": "LEFT",
                    }.get(ch3, "")
                return "ESC"
            if ch == "\x03":
                return "CTRL_C"
            if ch in ("\r", "\n"):
                return "ENTER"
            if ch in ("k", "w"):
                return "UP"
            if ch in ("j", "s"):
                return "DOWN"
            return ""
        return None
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


class DebugConsoleController:
    """矢印キー・Enter・Esc で操作できる CUI デバッグコンソールの状態管理。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self.menu_stack: list[str] = ["root"]
        self.cursor_stack: list[int] = [0]
        self.last_status: str = "待機中（矢印キーで選択、Enterで実行、Escで戻る）"
        self.should_exit: bool = False
        self._billing_lock = threading.Lock()

    @property
    def current_menu_id(self) -> str:
        return self.menu_stack[-1]

    @property
    def current_cursor(self) -> int:
        return self.cursor_stack[-1]

    def _run_coro(self, coro, *, timeout: float = 15.0, cancel_on_timeout: bool = True):
        loop = getattr(self.bot, "loop", None)
        if loop is None or not loop.is_running():
            coro.close()
            raise RuntimeError("Bot のイベントループがまだ起動していません。")
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:
            coro.close()
            raise
        try:
            return fut.result(timeout=timeout)
        except TimeoutError as exc:
            if cancel_on_timeout:
                fut.cancel()
            raise TimeoutError(f"処理が {timeout:.0f} 秒以内に完了しませんでした。") from exc

    def _run_billing_locked(self, *, force: bool, timeout: float = 60.0) -> tuple[int, int, int]:
        if not self._billing_lock.acquire(blocking=False):
            raise RuntimeError("すでに引き落とし処理を実行中です。完了を待ってから再実行してください。")
        loop = getattr(self.bot, "loop", None)
        if loop is None or not loop.is_running():
            self._billing_lock.release()
            raise RuntimeError("Bot のイベントループがまだ起動していません。")
        coro = process_sub_role_billing(self.bot, force=force)
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:
            coro.close()
            self._billing_lock.release()
            raise
        fut.add_done_callback(lambda _f: self._billing_lock.release())
        try:
            return fut.result(timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError(
                f"処理が {timeout:.0f} 秒以内に完了しませんでした（二重課金防止のため完了まで再実行はロックされます）。"
            ) from exc

    def _action_force_billing(self) -> str:
        renewed, revoked, skipped = self._run_billing_locked(force=True, timeout=60.0)
        self.menu_stack = ["root"]
        self.cursor_stack = [0]
        return (
            f"強制引き落とし完了: 更新 {renewed}件 / 残高不足等で剥奪・中止 {revoked}件 / スキップ {skipped}件"
        )

    def _action_cancel_force_billing(self) -> str:
        self.menu_stack = ["root"]
        self.cursor_stack = [0]
        return "サブスクロール強制引き落としをキャンセルしました。"

    def _action_due_billing(self) -> str:
        renewed, revoked, skipped = self._run_billing_locked(force=False, timeout=60.0)
        return (
            f"期限到来分チェック完了: 更新 {renewed}件 / 剥奪・中止 {revoked}件 / スキップ {skipped}件"
        )

    def _action_set_omikuji_tier(self, tier_name: str | None) -> str:
        self.bot.debug_next_omikuji_tier = tier_name
        if tier_name is None:
            return "次回おみくじティア指定を解除しました（通常抽選）。"
        return f"次回おみくじティアを「{tier_name}」に指定しました。"

    def _action_set_slot_outcome(self, outcome: str | None, label: str) -> str:
        self.bot.debug_next_slot_outcome = outcome
        if outcome is None:
            return "次回スロット出目指定を解除しました（通常抽選）。"
        return f"次回スロット出目を「{label}」に指定しました。"

    def _action_set_shinkei_result(self, result_key: str | None, label: str) -> str:
        self.bot.debug_next_shinkei_result = result_key
        if result_key is None:
            return "次回神経衰弱の結果すり替えを解除しました（通常結果）。"
        return f"次回神経衰弱の結果を「{label}」に指定しました。"

    def _action_trigger_binjou(self) -> str:
        async def _send() -> str:
            attempted = False
            for guild in self.bot.guilds:
                settings = self.bot.storage.get_guild_settings(guild.id)
                if settings.binjou_channels_inverted:
                    excluded = set(settings.binjou_channel_ids)
                    for ch in guild.text_channels:
                        if ch.id not in excluded:
                            attempted = True
                            msg = random.choice(BINJOU_MESSAGES)
                            try:
                                await ch.send(msg)
                            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                                continue
                            return f"ギルド「{guild.name}」の <#{ch.id}> に便乗イベントを発火しました。"
                elif settings.binjou_channel_ids:
                    for ch_id in settings.binjou_channel_ids:
                        ch = self.bot.get_channel(ch_id)
                        if (
                            ch is not None
                            and hasattr(ch, "send")
                            and getattr(getattr(ch, "guild", None), "id", None) == guild.id
                        ):
                            attempted = True
                            msg = random.choice(BINJOU_MESSAGES)
                            try:
                                await ch.send(msg)
                            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                                continue
                            return f"ギルド「{guild.name}」の <#{ch_id}> に便乗イベントを発火しました。"
            if attempted:
                return "送信権限のある便乗有効チャンネルが見つかりませんでした。"
            return "便乗有効チャンネルが設定されているギルドが見つかりませんでした。"

        return self._run_coro(_send())

    def _action_sync_commands(self) -> str:
        synced = self._run_coro(self.bot.sync_commands(force=True))
        return f"スラッシュコマンドを {len(synced)} 件強制再同期しました。"

    def _action_show_status(self) -> str:
        if getattr(self.bot.storage, "is_closed", False):
            return "ストレージは既にクローズされています。"

        async def _collect_counts() -> tuple[int, int]:
            return len(self.bot.guilds), len(self.bot.users)

        guild_count, user_count = self._run_coro(_collect_counts(), timeout=5.0)
        subs = self.bot.storage.get_all_subscriptions()
        return (
            f"ギルド数: {guild_count} / キャッシュユーザー数: {user_count} / "
            f"有効サブスク契約数: {len(subs)}"
        )

    def _safe_close_bot(self) -> None:
        try:
            loop = getattr(self.bot, "loop", None)
            if loop is not None and loop.is_running():
                if threading.get_ident() == getattr(loop, "_thread_id", None):
                    loop.create_task(self.bot.close())
                else:
                    fut = asyncio.run_coroutine_threadsafe(self.bot.close(), loop)
                    try:
                        fut.result(timeout=5.0)
                    except Exception:
                        pass
                return
        except AttributeError:
            pass
        try:
            signal.raise_signal(signal.SIGINT)
        except Exception:
            pass

    def _action_shutdown(self) -> str:
        self.should_exit = True
        self._safe_close_bot()
        return "Bot の終了処理を開始しました..."

    def _action_restart(self) -> str:
        self.bot.debug_restart_requested = True
        self.should_exit = True
        self._safe_close_bot()
        return "Bot の再起動処理を開始しました..."

    def _clear_loaded_cog_states(self) -> None:
        """ロード済み Cog のインメモリ状態・予定タスクを安全にクリアする。"""
        cogs = getattr(self.bot, "cogs", None)
        if not isinstance(cogs, Mapping):
            return

        proxy_cog = cogs.get("ProxyCog")
        if proxy_cog is not None:
            for attr in (
                "_latest_launcher_ids",
                "_active_proxy_channels",
                "_pending_replies",
                "_last_launcher_repost_time",
                "_has_pending_throttle_request",
                "_pending_clicked_launchers",
                "_user_cooldowns",
            ):
                container = getattr(proxy_cog, attr, None)
                if isinstance(container, (dict, set)):
                    container.clear()
            throttle_tasks = getattr(proxy_cog, "_pending_throttle_tasks", None)
            if isinstance(throttle_tasks, dict):
                for task in list(throttle_tasks.values()):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                throttle_tasks.clear()
            bulk_tasks = getattr(proxy_cog, "_bulk_delete_tasks", None)
            if isinstance(bulk_tasks, set):
                for task in list(bulk_tasks):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                bulk_tasks.clear()

        bump_cog = cogs.get("BumpNotifyCog")
        if bump_cog is not None:
            bump_tasks = getattr(bump_cog, "_tasks", None)
            if isinstance(bump_tasks, dict):
                for task in list(bump_tasks.values()):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                bump_tasks.clear()
            processed_ids = getattr(bump_cog, "_processed_message_ids", None)
            if processed_ids is not None and hasattr(processed_ids, "clear"):
                processed_ids.clear()
            cmd_ids = getattr(bump_cog, "_command_ids", None)
            if isinstance(cmd_ids, dict):
                cmd_ids.clear()

        stage_cog = cogs.get("StageRequestCog")
        if stage_cog is not None:
            pending_reqs = getattr(stage_cog, "_pending_requests", None)
            if isinstance(pending_reqs, dict):
                for view in list(pending_reqs.values()):
                    if view is not None and hasattr(view, "stop"):
                        try:
                            view.stop()
                        except Exception:
                            pass
                pending_reqs.clear()
            for attr in ("_request_timeouts", "_hand_raise_cooldowns"):
                container = getattr(stage_cog, attr, None)
                if isinstance(container, dict):
                    container.clear()

        tadocoin_cog = cogs.get("TadocoinCog")
        if tadocoin_cog is not None:
            for attr in ("_chat_cooldowns", "_slot_cooldowns"):
                container = getattr(tadocoin_cog, attr, None)
                if isinstance(container, dict):
                    container.clear()

        general_cog = cogs.get("GeneralCog")
        if general_cog is not None:
            for attr in ("_kenja_until", "_ikisugi_until"):
                container = getattr(general_cog, attr, None)
                if isinstance(container, dict):
                    container.clear()

        binjou_cog = cogs.get("BinjouCog")
        if binjou_cog is not None:
            for attr in ("_pending_queues", "_silenced_until"):
                container = getattr(binjou_cog, attr, None)
                if isinstance(container, dict):
                    container.clear()
            workers = getattr(binjou_cog, "_active_workers", None)
            if isinstance(workers, dict):
                for task in list(workers.values()):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                workers.clear()

        try:
            from yajubot.cogs.poker import _ACTIVE_POKER_LOBBIES, _ACTIVE_POKER_TABLES
            for lobby in list(_ACTIVE_POKER_LOBBIES):
                if lobby.bot is self.bot and not lobby.is_closed:
                    lobby.is_closed = True
                    lobby.players.clear()
                    lobby.stop()
            for table_view in list(_ACTIVE_POKER_TABLES):
                if table_view.bot is self.bot and not table_view.is_closed:
                    table_view.is_closed = True
                    table_view.stop()
        except Exception:
            pass

        try:
            from yajubot.cogs.othello import _ACTIVE_OTHELLO_BOARDS, _ACTIVE_OTHELLO_LOBBIES
            for lobby in list(_ACTIVE_OTHELLO_LOBBIES):
                if lobby.bot is self.bot and not lobby.is_closed:
                    lobby.is_closed = True
                    lobby.players.clear()
                    lobby.stop()
            for board in list(_ACTIVE_OTHELLO_BOARDS):
                if board.bot is self.bot and not board.game.is_aborted:
                    board.game.is_aborted = True
                    board._payout_done = True
                    board.stop()
        except Exception:
            pass

        for flag_attr in (
            "debug_next_omikuji_tier",
            "debug_next_slot_outcome",
            "debug_next_shinkei_result",
        ):
            if hasattr(self.bot, flag_attr):
                setattr(self.bot, flag_attr, None)

        if proxy_cog is not None:
            app_emojis = getattr(proxy_cog, "_app_emojis_cache", None)
            if isinstance(app_emojis, dict):
                app_emojis.clear()
        try:
            from yajubot.cogs.tadocoin import _SLOT_SYMBOLS_CACHE
            _SLOT_SYMBOLS_CACHE.clear()
        except Exception:
            pass
        cancelled_tasks: list[asyncio.Task] = []
        try:
            from yajubot.cogs.admin import _ADMIN_BACKGROUND_TASKS
            for task in list(_ADMIN_BACKGROUND_TASKS):
                if isinstance(task, asyncio.Task) and not task.done():
                    task.cancel()
                    cancelled_tasks.append(task)
            _ADMIN_BACKGROUND_TASKS.clear()
        except Exception:
            pass
        try:
            from yajubot import _clear_module_webhook_caches
            _clear_module_webhook_caches()
        except Exception:
            pass
        return cancelled_tasks

    def _action_reset_all_data(self) -> str:
        if self.bot.is_closed() or getattr(self.bot.storage, "is_closed", False):
            return "Bot またはストレージが既にクローズされているため実行できません。"
        if not self._billing_lock.acquire(blocking=False):
            return "サブスク引き落とし処理が実行中のため、完了を待ってから再実行してください。"
        try:
            loop = getattr(self.bot, "loop", None)
            if loop is not None and loop.is_running():
                if threading.get_ident() == getattr(loop, "_thread_id", None):
                    self._clear_loaded_cog_states()
                else:
                    async def _clear_on_loop() -> None:
                        tasks = self._clear_loaded_cog_states()
                        if tasks:
                            await asyncio.gather(*tasks, return_exceptions=True)

                    self._run_coro(_clear_on_loop(), timeout=5.0)
            else:
                self._clear_loaded_cog_states()
            self.bot.storage.reset_all_data()
            self.menu_stack = ["root"]
            self.cursor_stack = [0]
            return "💥 全データを完全に初期化しました（DB・設定・タドコイン・ログ等）。"
        finally:
            self._billing_lock.release()

    def _action_cancel_reset(self) -> str:
        self.menu_stack = ["root"]
        self.cursor_stack = [0]
        return "全データリセットをキャンセルしました。"

    def current_items(self) -> list[MenuItem]:
        menu_id = self.current_menu_id
        if menu_id == "root":
            return [
                MenuItem(
                    "📊 Bot ステータス表示",
                    action=self._action_show_status,
                ),
                MenuItem(
                    "🎴 次回おみくじ（ガチャ）ティア指定",
                    submenu_id="omikuji",
                ),
                MenuItem(
                    "🎰 次回スロット出目指定",
                    submenu_id="slot",
                ),
                MenuItem(
                    "⚡ 強制イベント発火・管理操作",
                    submenu_id="events",
                ),
                MenuItem(
                    "💳 サブスクロール強制引き落とし実行（要確認）",
                    submenu_id="force_billing_confirm",
                ),
                MenuItem(
                    "💥 全データリセット（危険）",
                    submenu_id="reset_confirm_1",
                ),
                MenuItem(
                    "🔄 コマンド強制同期",
                    action=self._action_sync_commands,
                ),
                MenuItem(
                    "🃏 次回神経衰弱の結果すり替え指定",
                    submenu_id="shinkei",
                ),
                MenuItem(
                    "🔄 Bot を再起動",
                    action=self._action_restart,
                ),
                MenuItem(
                    "🛑 Bot を安全に終了",
                    action=self._action_shutdown,
                ),
            ]

        if menu_id == "force_billing_confirm":
            return [
                MenuItem(
                    "いいえ（キャンセルしてメインへ戻る）",
                    action=self._action_cancel_force_billing,
                ),
                MenuItem(
                    "はい（全サーバーのサブスクロールを即時強制引き落とし）",
                    action=self._action_force_billing,
                ),
            ]

        if menu_id == "omikuji":
            items = [
                MenuItem(
                    f"指定: {t.name}",
                    action=lambda name=t.name: self._action_set_omikuji_tier(name),
                )
                for t in OMIKUJI_TIERS
            ]
            items.append(
                MenuItem(
                    "指定解除（通常抽選に戻す）",
                    action=lambda: self._action_set_omikuji_tier(None),
                )
            )
            return items

        if menu_id == "slot":
            return [
                MenuItem(
                    "指定: ｲｷｽｷﾞｼﾞｬｯｸﾎﾟｯﾄ (特賞3つ揃い)",
                    action=lambda: self._action_set_slot_outcome(
                        "jackpot", "ｲｷｽｷﾞｼﾞｬｯｸﾎﾟｯﾄ"
                    ),
                ),
                MenuItem(
                    "指定: ヤジュヤジュ勝利 (通常3つ揃い)",
                    action=lambda: self._action_set_slot_outcome(
                        "three_kind", "ヤジュヤジュ勝利"
                    ),
                ),
                MenuItem(
                    "指定: 小当たり (2つ揃い)",
                    action=lambda: self._action_set_slot_outcome(
                        "two_kind", "小当たり"
                    ),
                ),
                MenuItem(
                    "指定: ハズレ",
                    action=lambda: self._action_set_slot_outcome("loss", "ハズレ"),
                ),
                MenuItem(
                    "指定解除（通常抽選に戻す）",
                    action=lambda: self._action_set_slot_outcome(None, ""),
                ),
            ]

        if menu_id == "shinkei":
            return [
                MenuItem(
                    "指定: 🌟 完全ノーミス最短クリア（隠し実績）",
                    action=lambda: self._action_set_shinkei_result(
                        "perfect", "完全ノーミス最短クリア"
                    ),
                ),
                MenuItem(
                    "指定: ⚡ 1.5倍（ハヤスギィ！ボーナス）",
                    action=lambda: self._action_set_shinkei_result(
                        "fast", "1.5倍ボーナス"
                    ),
                ),
                MenuItem(
                    "指定: ✨ 1.0倍（規定手数内）",
                    action=lambda: self._action_set_shinkei_result(
                        "normal", "1.0倍"
                    ),
                ),
                MenuItem(
                    "指定: 🐢 0.5倍（ギリギリクリア）",
                    action=lambda: self._action_set_shinkei_result(
                        "slow", "0.5倍"
                    ),
                ),
                MenuItem(
                    "指定: 💀 手数オーバー（獲得なし）",
                    action=lambda: self._action_set_shinkei_result(
                        "over", "手数オーバー"
                    ),
                ),
                MenuItem(
                    "指定解除（通常結果に戻す）",
                    action=lambda: self._action_set_shinkei_result(None, ""),
                ),
            ]

        if menu_id == "events":
            return [
                MenuItem(
                    "🗣️ 便乗メッセージ強制発火",
                    action=self._action_trigger_binjou,
                ),
                MenuItem(
                    "🪙 サブスク定期課金即時チェック（期限到来分）",
                    action=self._action_due_billing,
                ),
                MenuItem(
                    "🔄 スラッシュコマンド再同期",
                    action=self._action_sync_commands,
                ),
                MenuItem(
                    "📊 Bot ステータス表示",
                    action=self._action_show_status,
                ),
            ]

        if menu_id == "reset_confirm_1":
            return [
                MenuItem(
                    "キャンセル（メインメニューへ戻る）",
                    action=self._action_cancel_reset,
                ),
                MenuItem(
                    "⚠️ [確認 1/3] 本当に全データを削除しますか？ -> 次へ進む",
                    submenu_id="reset_confirm_2",
                ),
            ]

        if menu_id == "reset_confirm_2":
            return [
                MenuItem(
                    "キャンセル（メインメニューへ戻る）",
                    action=self._action_cancel_reset,
                ),
                MenuItem(
                    "⚠️ [確認 2/3] 取り消せません！本当に初期化しますか？ -> 最終確認へ",
                    submenu_id="reset_confirm_3",
                ),
            ]

        if menu_id == "reset_confirm_3":
            return [
                MenuItem(
                    "キャンセル（メインメニューへ戻る）",
                    action=self._action_cancel_reset,
                ),
                MenuItem(
                    "💥 [最終確認 3/3] 全データを完全に消去して実行する",
                    action=self._action_reset_all_data,
                ),
            ]

        return []

    def handle_key(self, key: str) -> None:
        items = self.current_items()
        if not items:
            return
        if key == "UP":
            self.cursor_stack[-1] = (self.current_cursor - 1) % len(items)
        elif key == "DOWN":
            self.cursor_stack[-1] = (self.current_cursor + 1) % len(items)
        elif key == "ESC":
            if len(self.menu_stack) > 1:
                self.menu_stack.pop()
                self.cursor_stack.pop()
                self.last_status = "前のメニューに戻りました。"
        elif key == "ENTER":
            item = items[self.current_cursor]
            if item.submenu_id is not None:
                self.menu_stack.append(item.submenu_id)
                self.cursor_stack.append(0)
            elif item.action is not None:
                try:
                    self.last_status = item.action()
                except Exception as exc:
                    detail = str(exc) or type(exc).__name__
                    self.last_status = f"エラー: {detail}"

    def render(self) -> str:
        menu_titles = {
            "root": "メインメニュー",
            "omikuji": "次回おみくじ（ガチャ）ティア指定",
            "slot": "次回スロット出目指定",
            "shinkei": "次回神経衰弱の結果すり替え指定",
            "events": "強制イベント発火・管理操作",
            "force_billing_confirm": "⚠️ サブスクロール強制引き落とし 確認",
            "reset_confirm_1": "⚠️ 全データリセット 確認 1/3",
            "reset_confirm_2": "⚠️ 全データリセット 確認 2/3",
            "reset_confirm_3": "💥 全データリセット 最終確認 3/3",
        }
        lines = [
            "============================================================",
            f" yajubot デバッグコンソール [{menu_titles.get(self.current_menu_id, '')}]",
            " 操作: ↑/↓ 移動 | Enter 決定 | Esc 戻る",
            "------------------------------------------------------------",
            f" 次回おみくじ強制: {self.bot.debug_next_omikuji_tier or 'なし（通常）'}",
            f" 次回スロット強制: {self.bot.debug_next_slot_outcome or 'なし（通常）'}",
            f" 次回神経衰弱強制: {self.bot.debug_next_shinkei_result or 'なし（通常）'}",
            "------------------------------------------------------------",
        ]
        for idx, item in enumerate(self.current_items()):
            prefix = " ▶ " if idx == self.current_cursor else "   "
            lines.append(f"{prefix}{item.label}")
        lines.extend(
            [
                "------------------------------------------------------------",
                f" 状態: {self.last_status}",
                "============================================================",
            ]
        )
        return "\n".join(lines)


def start_debug_console_thread(bot: YajuBot) -> tuple[threading.Thread, threading.Event] | None:
    """ENABLE_DEBUG_CONSOLE=1 かつ対話的コンソール（TTY）が利用可能な場合に CUI デバッグスレッドを起動する。"""
    enabled = os.environ.get("ENABLE_DEBUG_CONSOLE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if not enabled:
        return None
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None

    _enable_windows_ansi()
    stop_event = threading.Event()
    controller = DebugConsoleController(bot)

    def _worker() -> None:
        try:
            # Bot の起動ログが少し落ち着いてから初回描画
            time.sleep(1.0)
            while not stop_event.is_set() and not controller.should_exit:
                output = "\x1b[2J\x1b[H" + controller.render() + "\n"
                with STDOUT_LOCK:
                    sys.stdout.write(output)
                    sys.stdout.flush()
                key = _read_key(stop_event)
                if key is None:
                    break
                if key == "CTRL_C":
                    controller._action_shutdown()
                    break
                if key:
                    controller.handle_key(key)
        except Exception as exc:
            logger.warning("デバッグコンソールスレッドが終了しました: %s", exc)

    thread = threading.Thread(
        target=_worker, name="yajubot-debug-console", daemon=True
    )
    thread.start()
    return thread, stop_event
