"""プロセスコンソール上で動作する CUI デバッグコンソール（矢印キー / Enter / Esc 操作）。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import random
import signal
import sys
import threading
import time
from typing import Any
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
        self._pending_futures_lock = threading.Lock()
        self._pending_futures: set[concurrent.futures.Future] = set()
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    @property
    def current_menu_id(self) -> str:
        return self.menu_stack[-1]

    @property
    def current_cursor(self) -> int:
        return self.cursor_stack[-1]

    def _untrack_future(self, done_fut: concurrent.futures.Future) -> None:
        with self._pending_futures_lock:
            self._pending_futures.discard(done_fut)

    def _track_future(self, fut: concurrent.futures.Future) -> None:
        with self._pending_futures_lock:
            self._pending_futures.add(fut)
        fut.add_done_callback(self._untrack_future)

    def wait_for_pending_tasks(self, timeout: float = 5.0) -> None:
        """デバッグコンソールから投入された実行中タスクの完了を待機する。"""
        with self._pending_futures_lock:
            pending = [f for f in self._pending_futures if not f.done()]
        if not pending:
            return
        concurrent.futures.wait(pending, timeout=timeout)

    async def wait_closed(self, timeout: float = 5.0) -> None:
        """イベントループ上でデバッグコンソールから投入された実行中タスクの完了を待機し、超過分はキャンセル完了まで待つ。"""
        with self._pending_futures_lock:
            self.should_exit = True
            stop_event = getattr(self, "_stop_event", None)
            if stop_event is not None:
                stop_event.set()
        # 直前に run_coroutine_threadsafe で投入されたタスクが _pending_tasks に登録されるよう1ティック譲る
        await asyncio.sleep(0)
        pending_tasks = [t for t in list(self._pending_tasks) if not t.done()]
        if pending_tasks:
            done_t, still_t = await asyncio.wait(pending_tasks, timeout=timeout)
            for t in done_t:
                if not t.cancelled():
                    t.exception()
            if still_t:
                for t in still_t:
                    t.cancel()
                done_c, _ = await asyncio.wait(still_t, timeout=1.0)
                for t in done_c:
                    if not t.cancelled():
                        t.exception()
        with self._pending_futures_lock:
            pending = [f for f in self._pending_futures if not f.done()]
        if pending:
            loop = asyncio.get_running_loop()
            pairs = [(fut, asyncio.wrap_future(fut, loop=loop)) for fut in pending]
            wrapped = [w for _, w in pairs]
            done, pending_wrapped = await asyncio.wait(
                wrapped, timeout=0.05 if pending_tasks else timeout
            )
            for wf in done:
                if not wf.cancelled():
                    wf.exception()
            if pending_wrapped:
                for orig_fut, wf in pairs:
                    if wf in pending_wrapped:
                        orig_fut.cancel()
                        wf.cancel()
                done_c2, _ = await asyncio.wait(pending_wrapped, timeout=1.0)
                for wf in done_c2:
                    if not wf.cancelled():
                        wf.exception()
        # キャンセルされた run_coroutine_threadsafe 由来タスクの unwind 完了まで待機する
        remaining_tasks = [t for t in list(self._pending_tasks) if not t.done()]
        if remaining_tasks:
            for t in remaining_tasks:
                t.cancel()
            done_rem, _ = await asyncio.wait(remaining_tasks, timeout=1.0)
            for t in done_rem:
                if not t.cancelled():
                    t.exception()

    def _run_coro(self, coro, *, timeout: float = 15.0, cancel_on_timeout: bool = True):
        loop = getattr(self.bot, "loop", None)
        if loop is None or not loop.is_running():
            coro.close()
            raise RuntimeError("Bot のイベントループがまだ起動していません。")
        async def _tracked_coro():
            task = asyncio.current_task()
            if task is not None:
                self._pending_tasks.add(task)
            try:
                return await coro
            finally:
                if task is not None:
                    self._pending_tasks.discard(task)

        with self._pending_futures_lock:
            if (
                self.should_exit
                or getattr(self.bot, "_closing", False) is True
                or self.bot.is_closed() is True
            ):
                coro.close()
                raise RuntimeError("Bot が終了処理中のためデバッグコマンドを実行できません。")
            wrapped_coro = _tracked_coro()
            try:
                fut = asyncio.run_coroutine_threadsafe(wrapped_coro, loop)
            except BaseException:
                wrapped_coro.close()
                coro.close()
                raise
            self._pending_futures.add(fut)
        fut.add_done_callback(self._untrack_future)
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

        async def _tracked_billing_coro():
            task = asyncio.current_task()
            if task is not None:
                self._pending_tasks.add(task)
            try:
                return await coro
            finally:
                if task is not None:
                    self._pending_tasks.discard(task)

        with self._pending_futures_lock:
            if (
                self.should_exit
                or getattr(self.bot, "_closing", False) is True
                or self.bot.is_closed() is True
            ):
                coro.close()
                self._billing_lock.release()
                raise RuntimeError("Bot が終了処理中のため引き落とし処理を実行できません。")
            wrapped_coro = _tracked_billing_coro()
            try:
                fut = asyncio.run_coroutine_threadsafe(wrapped_coro, loop)
            except BaseException:
                wrapped_coro.close()
                coro.close()
                self._billing_lock.release()
                raise
            self._pending_futures.add(fut)
        fut.add_done_callback(self._untrack_future)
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
        synced = self._run_coro(self.bot.sync_commands(force=True), timeout=120.0)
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

    def _clear_loaded_cog_states(self) -> list[asyncio.Task]:
        """ロード済み Cog のインメモリ状態・予定タスクを安全にクリアする。"""
        cancelled_tasks: list[asyncio.Task] = []
        cogs = getattr(self.bot, "cogs", None)
        if not isinstance(cogs, Mapping):
            return cancelled_tasks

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
                "_autocomplete_cache",
            ):
                container = getattr(proxy_cog, attr, None)
                if isinstance(container, (dict, set)):
                    container.clear()
            throttle_tasks = getattr(proxy_cog, "_pending_throttle_tasks", None)
            if isinstance(throttle_tasks, dict):
                for task in list(throttle_tasks.values()):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                        cancelled_tasks.append(task)
                throttle_tasks.clear()
            bulk_tasks = getattr(proxy_cog, "_bulk_delete_tasks", None)
            if isinstance(bulk_tasks, set):
                for task in list(bulk_tasks):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                        cancelled_tasks.append(task)
                bulk_tasks.clear()

        bump_cog = cogs.get("BumpNotifyCog")
        if bump_cog is not None:
            bump_tasks = getattr(bump_cog, "_tasks", None)
            if isinstance(bump_tasks, dict):
                for task in list(bump_tasks.values()):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                        cancelled_tasks.append(task)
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
            hand_raise_views = getattr(stage_cog, "_hand_raise_views", None)
            if hand_raise_views is not None:
                for prompt_v in list(hand_raise_views):
                    if hasattr(prompt_v, "stop"):
                        try:
                            prompt_v.stop()
                        except Exception:
                            pass
                hand_raise_views.clear()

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
            for attr in ("_pending_queues", "_silenced_until", "_last_nanjia_by_guild", "_forbidden_until"):
                container = getattr(binjou_cog, attr, None)
                if isinstance(container, dict):
                    container.clear()
            workers = getattr(binjou_cog, "_active_workers", None)
            if isinstance(workers, dict):
                for task in list(workers.values()):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                        cancelled_tasks.append(task)
                workers.clear()

        try:
            from yajubot.cogs.poker import (
                _ACTIVE_POKER_AUX_VIEWS,
                _ACTIVE_POKER_LOBBIES,
                _ACTIVE_POKER_TABLES,
            )
            for lobby in list(_ACTIVE_POKER_LOBBIES):
                if lobby.bot is self.bot and not lobby.is_closed:
                    lobby.is_closed = True
                    lobby.players.clear()
                    lobby.stop()
            for table_view in list(_ACTIVE_POKER_TABLES):
                if table_view.bot is self.bot:
                    for task_attr in ("_turn_timer_task", "_resync_task"):
                        task = getattr(table_view, task_attr, None)
                        if isinstance(task, asyncio.Task) and not task.done():
                            cancelled_tasks.append(task)
                    table_view.is_closed = True
                    table_view.stop()
            for aux in list(_ACTIVE_POKER_AUX_VIEWS):
                if getattr(aux, "bot", None) in (None, self.bot):
                    if hasattr(aux, "is_closed"):
                        aux.is_closed = True
                    aux.stop()
        except Exception:
            pass

        try:
            from yajubot.cogs.othello import (
                _ACTIVE_OTHELLO_AUX_VIEWS,
                _ACTIVE_OTHELLO_BOARDS,
                _ACTIVE_OTHELLO_LOBBIES,
            )
            for lobby in list(_ACTIVE_OTHELLO_LOBBIES):
                if lobby.bot is self.bot and not lobby.is_closed:
                    lobby.is_closed = True
                    lobby.players.clear()
                    lobby.stop()
            for board in list(_ACTIVE_OTHELLO_BOARDS):
                if board.bot is self.bot:
                    for task_attr in ("_turn_timer_task", "_resync_task"):
                        task = getattr(board, task_attr, None)
                        if isinstance(task, asyncio.Task) and not task.done():
                            cancelled_tasks.append(task)
                    board.game.is_aborted = True
                    board._payout_done = True
                    board.stop()
            for aux in list(_ACTIVE_OTHELLO_AUX_VIEWS):
                if getattr(aux, "bot", None) in (None, self.bot):
                    if hasattr(aux, "is_closed"):
                        aux.is_closed = True
                    aux.stop()
        except Exception:
            pass

        try:
            from yajubot.cogs.shinkei import _ACTIVE_SHINKEI_AUX_VIEWS, _ACTIVE_SHINKEI_BOARDS
            for board in list(_ACTIVE_SHINKEI_BOARDS):
                board_bot = getattr(board, "_bot", None)
                if board_bot is None or board_bot is self.bot:
                    for task_attr in ("_deadline_task", "_turn_timer_task", "_resync_task"):
                        task = getattr(board, task_attr, None)
                        if isinstance(task, asyncio.Task) and not task.done():
                            cancelled_tasks.append(task)
                    board.game.is_aborted = True
                    board.stop()
            for aux in list(_ACTIVE_SHINKEI_AUX_VIEWS):
                if getattr(aux, "bot", None) in (None, self.bot):
                    if hasattr(aux, "is_closed"):
                        aux.is_closed = True
                    aux.stop()
        except Exception:
            pass

        roulette_cog = cogs.get("RouletteCog")
        if roulette_cog is not None:
            active_elim_views = getattr(roulette_cog, "_active_elim_views", None)
            if isinstance(active_elim_views, set):
                for view in list(active_elim_views):
                    if view is not None:
                        try:
                            view._closed = True
                        except Exception:
                            pass
                        if hasattr(view, "stop"):
                            try:
                                view.stop()
                            except Exception:
                                pass
                active_elim_views.clear()
            watcher = getattr(roulette_cog, "_deadline_watcher", None)
            if watcher is not None and hasattr(watcher, "is_running") and watcher.is_running():
                task = watcher.get_task() if hasattr(watcher, "get_task") else None
                watcher.cancel()
                if isinstance(task, asyncio.Task) and not task.done():
                    cancelled_tasks.append(task)

        translate_cog = cogs.get("TranslateCog")
        if translate_cog is not None:
            cooldowns = getattr(translate_cog, "_user_cooldowns", None)
            if isinstance(cooldowns, dict):
                cooldowns.clear()

        vc_guard_cog = cogs.get("VcCameraGuardCog")
        if vc_guard_cog is not None:
            warn_cooldowns = getattr(vc_guard_cog, "_warn_cooldowns", None)
            if isinstance(warn_cooldowns, dict):
                warn_cooldowns.clear()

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
            proxy_cog._app_emojis_fetched = False
        try:
            from yajubot.cogs.tadocoin import _SLOT_SYMBOLS_CACHE
            _SLOT_SYMBOLS_CACHE.clear()
        except Exception:
            pass
        try:
            escrow_tasks: list[asyncio.Task] = []
            bot_escrow = getattr(self.bot, "_escrow_recovery_task", None)
            if isinstance(bot_escrow, asyncio.Task) and not bot_escrow.done():
                escrow_tasks.append(bot_escrow)
            lifecycle_cog = cogs.get("LifecycleEvents")
            if lifecycle_cog is not None:
                lc_escrow = getattr(lifecycle_cog, "_escrow_recovery_task", None)
                if (
                    isinstance(lc_escrow, asyncio.Task)
                    and not lc_escrow.done()
                    and lc_escrow not in escrow_tasks
                ):
                    escrow_tasks.append(lc_escrow)
            for task in escrow_tasks:
                task.cancel()
                cancelled_tasks.append(task)
        except Exception:
            pass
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

    def _restart_stopped_cog_loops(self) -> None:
        """全データリセット後に停止した定期監視ループを再開する。"""
        if self.bot.is_closed() is True or getattr(self.bot, "_closing", False) is True:
            return
        cogs = getattr(self.bot, "cogs", None)
        if not isinstance(cogs, Mapping):
            return
        roulette_cog = cogs.get("RouletteCog")
        if roulette_cog is not None:
            watcher = getattr(roulette_cog, "_deadline_watcher", None)
            if watcher is not None and hasattr(watcher, "is_running"):
                if not watcher.is_running():
                    try:
                        watcher.start()
                    except Exception:
                        logger.warning("全データリセット後の RouletteCog._deadline_watcher 再開に失敗しました。", exc_info=True)
                else:
                    w_task = watcher.get_task() if hasattr(watcher, "get_task") else None
                    if isinstance(w_task, asyncio.Task) and not w_task.done():
                        def _on_watcher_done(_t: asyncio.Task[Any]) -> None:
                            if (
                                self.bot.is_closed() is not True
                                and getattr(self.bot, "_closing", False) is not True
                                and not watcher.is_running()
                            ):
                                try:
                                    watcher.start()
                                except Exception:
                                    logger.warning("遅延完了後の RouletteCog._deadline_watcher 再開に失敗しました。", exc_info=True)
                        w_task.add_done_callback(_on_watcher_done)

    def _action_reset_all_data(self) -> str:
        if (
            self.should_exit
            or getattr(self.bot, "_closing", False) is True
            or self.bot.is_closed() is True
            or getattr(self.bot.storage, "is_closed", False) is True
        ):
            return "Bot またはストレージが終了処理中または既にクローズされているため実行できません。"
        if not self._billing_lock.acquire(blocking=False):
            return "サブスク引き落とし処理が実行中のため、完了を待ってから再実行してください。"
        lock_handed_off = False
        try:
            from yajubot.cogs import tadocoin

            loop = getattr(self.bot, "loop", None)
            if loop is not None and loop.is_running():
                if threading.get_ident() == getattr(loop, "_thread_id", None):
                    return "イベントループスレッド上からの同期リセットは安全のため実行できません（コンソールスレッドから実行してください）。"
                async def _clear_on_loop() -> bool:
                    billing_lock = tadocoin._get_sub_billing_run_lock(self.bot)
                    if billing_lock.locked():
                        return False
                    async with billing_lock:
                        if any(not t.done() for t in list(tadocoin._ACTIVE_TATSU_MIGRATION_TASKS)):
                            return False
                        setattr(self.bot, "_resetting_storage", True)
                        try:
                            tasks = self._clear_loaded_cog_states()
                            if tasks:
                                try:
                                    await asyncio.wait_for(
                                        asyncio.gather(*tasks, return_exceptions=True),
                                        timeout=3.0,
                                    )
                                except TimeoutError:
                                    logger.warning("全データリセット時のバックグラウンドタスク停止待機がタイムアウトしました。")
                            lifecycle_cog = self.bot.get_cog("LifecycleEvents")
                            daily_task = getattr(lifecycle_cog, "_daily_backup_task", None)
                            if daily_task is not None and daily_task.is_running():
                                dt = daily_task.get_task()
                                daily_task.cancel()
                                if dt is not None and not dt.done():
                                    try:
                                        await asyncio.wait_for(asyncio.gather(dt, return_exceptions=True), timeout=2.0)
                                    except TimeoutError:
                                        pass
                            setattr(
                                self.bot,
                                "_storage_reset_epoch",
                                getattr(self.bot, "_storage_reset_epoch", 0) + 1,
                            )
                            self.bot.storage.reset_all_data()
                            # 3秒待機ウィンドウ中に割り込んだイベント由来キャッシュをリセット直後に再クリアする
                            extra_tasks = self._clear_loaded_cog_states()
                            if extra_tasks:
                                try:
                                    await asyncio.wait_for(asyncio.gather(*extra_tasks, return_exceptions=True), timeout=2.0)
                                except TimeoutError:
                                    pass
                        finally:
                            setattr(self.bot, "_resetting_storage", False)
                            self._restart_stopped_cog_loops()
                            lifecycle_cog = self.bot.get_cog("LifecycleEvents")
                            daily_task = getattr(lifecycle_cog, "_daily_backup_task", None)
                            if (
                                daily_task is not None
                                and self.bot.is_closed() is not True
                                and getattr(self.bot, "_closing", False) is not True
                                and getattr(lifecycle_cog, "_unloaded", False) is not True
                            ):
                                if not daily_task.is_running():
                                    try:
                                        daily_task.start()
                                    except RuntimeError:
                                        pass
                                else:
                                    rem_dt = daily_task.get_task()
                                    if rem_dt is not None and not rem_dt.done():
                                        def _restart_daily_after_cancel(
                                            _fut, _dt=daily_task, _bot=self.bot, _lc=lifecycle_cog
                                        ) -> None:
                                            if (
                                                _bot.is_closed() is not True
                                                and getattr(_bot, "_closing", False) is not True
                                                and getattr(_lc, "_unloaded", False) is not True
                                                and not _dt.is_running()
                                            ):
                                                try:
                                                    _dt.start()
                                                except RuntimeError:
                                                    pass
                                        rem_dt.add_done_callback(_restart_daily_after_cancel)
                    return True

                async def _tracked_clear_on_loop() -> bool:
                    current_task = asyncio.current_task()
                    if current_task is not None:
                        self._pending_tasks.add(current_task)
                    try:
                        return await _clear_on_loop()
                    finally:
                        if current_task is not None:
                            self._pending_tasks.discard(current_task)

                coro = _tracked_clear_on_loop()
                with self._pending_futures_lock:
                    if (
                        self.should_exit
                        or getattr(self.bot, "_closing", False) is True
                        or self.bot.is_closed() is True
                    ):
                        coro.close()
                        return "Bot が終了処理中のため全データリセットを実行できません。"
                    try:
                        fut = asyncio.run_coroutine_threadsafe(coro, loop)
                    except BaseException:
                        coro.close()
                        raise
                    self._pending_futures.add(fut)
                    lock_handed_off = True
                fut.add_done_callback(self._untrack_future)
                fut.add_done_callback(lambda _f: self._billing_lock.release())
                try:
                    cleared = fut.result(timeout=25.0)
                except TimeoutError as exc:
                    raise TimeoutError(
                        "全データリセット処理が 25 秒以内に完了しませんでした（安全のため完了まで再実行はロックされます）。"
                    ) from exc
                if not cleared:
                    return "サブスク引き落とし処理または Tatsu ポイント移行処理が実行中のため、完了を待ってから再実行してください。"
            else:
                billing_lock = tadocoin._get_sub_billing_run_lock(self.bot)
                if billing_lock.locked():
                    return "サブスク引き落とし処理が実行中のため、完了を待ってから再実行してください。"
                self._clear_loaded_cog_states()
                self.bot.storage.reset_all_data()
            self.menu_stack = ["root"]
            self.cursor_stack = [0]
            return "💥 全データを完全に初期化しました（DB・設定・タドコイン・ログ等）。"
        finally:
            if not lock_handed_off:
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
    controller._stop_event = stop_event
    bot.debug_console = controller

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
        finally:
            controller.wait_for_pending_tasks(timeout=5.0)

    thread = threading.Thread(
        target=_worker, name="yajubot-debug-console", daemon=True
    )
    thread.start()
    return thread, stop_event
