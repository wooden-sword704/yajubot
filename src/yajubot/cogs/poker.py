"""タドコイン連携対応マルチプレイ・テキサスホールデムポーカー Cog。"""

from __future__ import annotations

import asyncio
import logging
import uuid
import random
import weakref

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.poker_engine import PokerTable, evaluate_best_hand
from yajubot.ratelimit import retry_on_ratelimit, safe_discord_call
from yajubot.storage import is_user_allowed_in_guild

_ACTIVE_POKER_TABLES: weakref.WeakSet[PokerTableView] = weakref.WeakSet()
_ACTIVE_POKER_AUX_VIEWS: weakref.WeakSet[discord.ui.View] = weakref.WeakSet()
_ACTIVE_POKER_LOBBIES: weakref.WeakSet[PokerLobbyView] = weakref.WeakSet()

logger = logging.getLogger(__name__)

MAX_POKER_PLAYERS = 6
MIN_POKER_PLAYERS = 2
TURN_TIMEOUT_SECONDS = 60.0
FREE_PRACTICE_CHIPS = 1000
NPC_BOT_ID = -1


def _format_player_name(user_id: int) -> str:
    return "**練習Bot**" if user_id == NPC_BOT_ID else f"<@{user_id}>"

PHASE_LABELS: dict[str, str] = {
    "WAITING": "待機中",
    "PREFLOP": "プリフロップ（手札のみ）",
    "FLOP": "フロップ（場札3枚）",
    "TURN": "ターン（場札4枚）",
    "RIVER": "リバー（場札5枚）",
    "SHOWDOWN": "ショーダウン（決着）",
}

POKER_HELP_TEXT = (
    "**🃏 テキサスホールデム 超かんたんルール**\n"
    "1. 全員に**自分だけが見えるカード2枚**が配られます（「🃏 手札を見る」で確認）。\n"
    "2. 場の真ん中に**全員共通のカードが最大5枚**開かれます（3枚 → 4枚目 → 5枚目）。\n"
    "3. **自分の2枚 ＋ 場の5枚＝計7枚**から、最強の5枚の組み合わせ（役）を作った人が勝ち！\n\n"
    "**🏆 役の強さ（強い順）**\n"
    "1. **ロイヤルストレートフラッシュ**: 同じマークの `10 J Q K A`\n"
    "2. **ストレートフラッシュ**: 同じマークで数字が5連番\n"
    "3. **フォーカード**: 同じ数字が4枚\n"
    "4. **フルハウス**: 同じ数字3枚 ＋ 別の数字2枚\n"
    "5. **フラッシュ**: 同じマークが5枚\n"
    "6. **ストレート**: 数字が5連番（マーク不問）\n"
    "7. **スリーカード**: 同じ数字が3枚\n"
    "8. **ツーペア**: 同じ数字のペアが2組\n"
    "9. **ワンペア**: 同じ数字のペアが1組\n"
    "10. **ハイカード**: 役なし（一番大きい数字で勝負）\n\n"
    "**🎮 操作ボタン**\n"
    "・**チェック**: 追加コインなしで次の人へ回す\n"
    "・**コール**: 相手のベット額と同額を出して勝負に乗る\n"
    "・**ベット / レイズ**: 賭け金を上乗せする\n"
    "・**オールイン**: 手持ちチップを全部賭ける\n"
    "・**フォールド**: 今回の勝負を降りる（賭けた分は戻らない）"
)


class PokerRaiseModal(discord.ui.Modal, title="ベット / レイズ額の入力"):
    """ベット・レイズ先の合計額を入力するモーダル。"""

    amount_input: discord.ui.TextInput = discord.ui.TextInput(
        label="このラウンドでの合計ベット額",
        placeholder="例: 100",
        required=True,
        max_length=10,
    )

    def __init__(
        self,
        table_view: PokerTableView,
        min_raise_to: int,
        max_raise_to: int,
        is_bet: bool,
        *,
        expected_hand: int,
        expected_phase: str,
        expected_turn_seq: int | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.table_view = table_view
        self.min_raise_to = min_raise_to
        self.max_raise_to = max_raise_to
        self.is_bet = is_bet
        self.expected_hand = expected_hand
        self.expected_phase = expected_phase
        self.expected_turn_seq = expected_turn_seq
        self.amount_input.label = (
            f"{'ベット' if is_bet else 'レイズ'}先の合計額（{min_raise_to:,}〜{max_raise_to:,}）"
        )
        self.amount_input.placeholder = str(min_raise_to)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_user_allowed_in_guild(
            interaction.user, self.table_view.bot.storage, self.table_view.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        raw = self.amount_input.value.strip().replace(",", "")
        try:
            target_amount = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "半角の整数で入力してくれよな〜。", ephemeral=True
            )
            return

        action = "bet" if self.is_bet else "raise"
        await self.table_view.handle_player_action(
            interaction,
            action,
            raise_to=target_amount,
            expected_hand=self.expected_hand,
            expected_phase=self.expected_phase,
            expected_turn_seq=self.expected_turn_seq,
        )


class _StalePokerRender(Exception):
    """より新しい盤面描画が開始されたため旧編集リトライを中断するための内部例外。"""


class PokerTableView(discord.ui.View):
    """進行中のポーカーテーブル View。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        host_id: int,
        table: PokerTable,
        *,
        is_real_tadocoin: bool,
        is_practice: bool = False,
        board_message: discord.Message | None = None,
        escrow_prefix: str | None = None,
    ) -> None:
        super().__init__(timeout=1800)
        self.bot = bot
        self.guild_id = guild_id
        self.host_id = host_id
        self.table = table
        self.is_real_tadocoin = is_real_tadocoin
        self.is_practice = is_practice
        self._board_message: discord.Message | None = board_message
        self._escrow_prefix = escrow_prefix
        self.lock = asyncio.Lock()
        self._edit_lock = asyncio.Lock()
        self._render_seq: int = 0
        self._last_synced_seq: int = 0
        self._resync_needed: bool = False
        self._escrow_sync_dirty: bool = False
        self._turn_timer_task: asyncio.Task[None] | None = None
        self._resync_task: asyncio.Task[None] | None = None
        self._turn_seq: int = 0
        self.is_closed = False
        self._cashed_out_ids: set[int] = set()
        _ACTIVE_POKER_TABLES.add(self)

        self._run_npc_turns()
        self._build_controls()
        self._restart_turn_timer()

    def _run_npc_turns(self) -> None:
        """練習モード時、手番が NPC_BOT_ID の間自動でアクションを進める。"""
        if not self.is_practice or self.is_closed:
            return
        for _ in range(32):
            if (
                self.is_closed
                or self.table.phase in ("WAITING", "SHOWDOWN")
                or self.table.current_player is None
                or self.table.current_player.user_id != NPC_BOT_ID
            ):
                break
            legal = self.table.get_legal_actions(NPC_BOT_ID)
            if legal is None:
                break
            if legal.can_check:
                if legal.can_bet_or_raise and random.random() < 0.25:
                    self.table.apply_action(
                        NPC_BOT_ID, "bet", raise_to=legal.min_raise_to
                    )
                else:
                    self.table.apply_action(NPC_BOT_ID, "check")
            else:
                fold_prob = 0.15 if legal.to_call <= self.table.big_blind * 3 else 0.45
                if random.random() < fold_prob:
                    self.table.apply_action(NPC_BOT_ID, "fold")
                else:
                    self.table.apply_action(NPC_BOT_ID, "call")
            self.table.last_action_text = self.table.last_action_text.replace(
                f"<@{NPC_BOT_ID}>", "練習Bot"
            )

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

    def _cancel_resync_task(self) -> None:
        current = asyncio.current_task()
        if (
            self._resync_task is not None
            and not self._resync_task.done()
            and self._resync_task is not current
        ):
            self._resync_task.cancel()
        self._resync_task = None

    def _schedule_resync(self) -> None:
        if self._board_message is None:
            return
        self._resync_needed = True
        if self._resync_task is not None and not self._resync_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._resync_task = loop.create_task(self._resync_worker())

    async def _resync_worker(self) -> None:
        delays = (1.5, 3.0, 6.0)
        stale_retries = 0
        fail_idx = 0
        try:
            while fail_idx < len(delays):
                self._resync_needed = False
                await asyncio.sleep(0.5 if stale_retries > 0 else delays[fail_idx])
                async with self.lock:
                    self._render_seq += 1
                    seq = self._render_seq
                    embed = self.build_embed()
                    view_arg: discord.ui.View | None = None if self.is_closed else self
                sync_state = await self._sync_board_message(
                    None,
                    embed,
                    view_arg,
                    target_seq=seq,
                    schedule_retry=False,
                    max_attempts=2,
                    max_wait=5.0,
                )
                if sync_state == "synced":
                    return
                if sync_state == "stale":
                    stale_retries += 1
                    if stale_retries >= 5:
                        if self._last_synced_seq >= self._render_seq:
                            return
                        stale_retries = 0
                    continue
                stale_retries = 0
                fail_idx += 1
            # SHOWDOWN 等で盤面更新が完全に不能になった場合は資金ロックを防ぐため全員精算して安全終了
            async with self.lock:
                if not self.is_closed:
                    self.table.last_action_text = (
                        "通信エラーにより盤面を更新できなかったため、テーブルを終了して全員精算したゾ。"
                    )
                    self._close_and_cashout_all()
        except asyncio.CancelledError:
            return
        finally:
            if self._resync_task is asyncio.current_task():
                self._resync_task = None
                if self._resync_needed and self._last_synced_seq < self._render_seq:
                    self._schedule_resync()

    def stop(self) -> None:
        self._cancel_turn_timer()
        self._cancel_resync_task()
        _ACTIVE_POKER_TABLES.discard(self)
        super().stop()

    async def _sync_board_message(
        self,
        interaction: discord.Interaction | None,
        embed: discord.Embed,
        view_arg: discord.ui.View | None,
        *,
        target_seq: int,
        schedule_retry: bool = True,
        max_attempts: int = 3,
        max_wait: float = 15.0,
    ) -> str:
        """盤面メッセージを順序保証付きで self.lock の外から更新し、メッセージ消失時は即精算終了する。"""
        message_missing = False
        synced = False
        async with self._edit_lock:
            if target_seq < self._render_seq:
                return "stale"
            if interaction is not None:
                try:
                    await asyncio.wait_for(
                        interaction.edit_original_response(embed=embed, view=view_arg),
                        timeout=15.0,
                    )
                    synced = True
                except discord.NotFound as exc:
                    logger.warning("ポーカー盤面の更新に失敗したゾ: %s", exc)
                    if getattr(exc, "code", None) == 10008:
                        message_missing = True
                except (discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError) as exc:
                    logger.warning("ポーカー盤面の更新に失敗したゾ: %s", exc)

            if not synced and not message_missing and self._board_message is not None:
                async def _do_fb_edit() -> object:
                    if target_seq < self._render_seq:
                        raise _StalePokerRender()
                    return await self._board_message.edit(embed=embed, view=view_arg)  # type: ignore[union-attr]
                try:
                    await retry_on_ratelimit(
                        _do_fb_edit,
                        context="poker.board_edit",
                        max_attempts=max_attempts,
                        max_wait=max_wait,
                    )
                    synced = True
                except _StalePokerRender:
                    return "stale"
                except discord.NotFound:
                    message_missing = True
                except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError) as exc:
                    logger.warning("ポーカー盤面のフォールバック更新に失敗したゾ: %s", exc)

        if synced:
            self._last_synced_seq = max(self._last_synced_seq, target_seq)
            if self._last_synced_seq >= self._render_seq:
                self._resync_needed = False
                self._cancel_resync_task()
            return "synced"
        if message_missing:
            async with self.lock:
                if not self.is_closed:
                    self.table.last_action_text = (
                        "盤面メッセージが削除されたため、テーブルを終了して全員精算したゾ。"
                    )
                    self._close_and_cashout_all()
            return "failed"
        if schedule_retry:
            self._schedule_resync()
        return "failed"

    async def on_timeout(self) -> None:
        embed: discord.Embed | None = None
        seq = 0
        async with self.lock:
            if self.is_closed:
                return
            self.table.last_action_text = (
                "操作がないまま時間切れになったため、テーブルを終了して全員精算したゾ。"
            )
            self._close_and_cashout_all()
            self._build_controls()
            self._render_seq += 1
            seq = self._render_seq
            embed = self.build_embed()
        if embed is not None and self._board_message is not None:
            await self._sync_board_message(None, embed, None, target_seq=seq)

    def _cancel_turn_timer(self) -> None:
        current = asyncio.current_task()
        if (
            self._turn_timer_task is not None
            and not self._turn_timer_task.done()
            and self._turn_timer_task is not current
        ):
            self._turn_timer_task.cancel()
        self._turn_timer_task = None

    def _restart_turn_timer(self) -> None:
        self._cancel_turn_timer()
        if self.is_closed or self.table.phase in ("WAITING", "SHOWDOWN"):
            return
        cp = self.table.current_player
        if cp is None:
            return
        expected_hand = self.table.hand_number
        expected_user_id = cp.user_id
        expected_turn_seq = self._turn_seq
        try:
            loop = asyncio.get_running_loop()
            self._turn_timer_task = loop.create_task(
                self._turn_timeout_worker(
                    expected_hand, expected_user_id, expected_turn_seq
                )
            )
        except RuntimeError:
            pass

    async def _turn_timeout_worker(
        self,
        expected_hand: int,
        expected_user_id: int,
        expected_turn_seq: int,
    ) -> None:
        try:
            await asyncio.sleep(TURN_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return

        embed: discord.Embed | None = None
        view_arg: discord.ui.View | None = None
        seq = 0
        async with self.lock:
            if self.is_closed or self.table.phase in ("WAITING", "SHOWDOWN"):
                return
            if (
                (self._resync_task is not None and not self._resync_task.done())
                or self._last_synced_seq < self._render_seq
            ):
                self._restart_turn_timer()
                return
            cp = self.table.current_player
            if (
                cp is None
                or self.table.hand_number != expected_hand
                or cp.user_id != expected_user_id
                or self._turn_seq != expected_turn_seq
            ):
                return
            legal = self.table.get_legal_actions(expected_user_id)
            if legal is None:
                return
            auto_action = "check" if legal.can_check else "fold"
            try:
                self.table.apply_action(expected_user_id, auto_action)  # type: ignore[arg-type]
                self.table.last_action_text += "（時間切れ自動）"
            except ValueError:
                return

            self._turn_seq += 1
            self._post_action_housekeeping()
            self._render_seq += 1
            seq = self._render_seq
            embed = self.build_embed()
            view_arg = None if self.is_closed else self

        if embed is not None and self._board_message is not None:
            await self._sync_board_message(None, embed, view_arg, target_seq=seq)

    def _sync_table_escrows(self) -> None:
        if not self.is_real_tadocoin or not self._escrow_prefix:
            return
        in_active_hand = self.table.phase not in ("WAITING", "SHOWDOWN")
        replace_all = getattr(self.bot.storage, "replace_game_escrows_by_prefix", None)
        if callable(replace_all):
            entries = [
                (
                    f"{self._escrow_prefix}{p.user_id}",
                    self.guild_id,
                    p.user_id,
                    p.chips + (p.total_bet if in_active_hand else 0),
                    "poker",
                )
                for p in self.table.players
                if p.user_id not in self._cashed_out_ids
            ]
            replace_all(self._escrow_prefix, entries)
            return
        upsert = getattr(self.bot.storage, "upsert_game_escrow", None)
        if not callable(upsert):
            return
        for p in self.table.players:
            if p.user_id in self._cashed_out_ids:
                continue
            amount = p.chips + (p.total_bet if in_active_hand else 0)
            upsert(
                f"{self._escrow_prefix}{p.user_id}",
                self.guild_id,
                p.user_id,
                amount,
                "poker",
            )

    def _refund_player(self, user_id: int, chips: int) -> None:
        if user_id in self._cashed_out_ids:
            return
        if self._escrow_sync_dirty:
            self._sync_table_escrows()
            self._escrow_sync_dirty = False
        refund_single = getattr(self.bot.storage, "refund_single_game_escrow", None)
        if self._escrow_prefix and callable(refund_single):
            refund_single(
                f"{self._escrow_prefix}{user_id}",
                self.guild_id,
                user_id,
                chips if self.is_real_tadocoin else 0,
            )
            self._cashed_out_ids.add(user_id)
            return
        if self._escrow_prefix:
            del_esc = getattr(self.bot.storage, "delete_game_escrow", None)
            if callable(del_esc):
                del_esc(f"{self._escrow_prefix}{user_id}")
        if self.is_real_tadocoin and chips > 0:
            self.bot.storage.add_tadocoin(self.guild_id, user_id, chips)
        self._cashed_out_ids.add(user_id)

    def _close_and_cashout_all(self) -> None:
        in_active_hand = self.table.phase not in ("WAITING", "SHOWDOWN")
        payouts: list[tuple[int, int, int]] = []
        pending_ids: list[int] = []
        for p in self.table.players:
            refund = p.chips + (p.total_bet if in_active_hand else 0)
            if p.user_id not in self._cashed_out_ids:
                pending_ids.append(p.user_id)
                if self.is_real_tadocoin and refund > 0:
                    payouts.append((self.guild_id, p.user_id, refund))
        settle = getattr(self.bot.storage, "settle_game_escrows", None)
        if self._escrow_prefix and callable(settle):
            settle(self._escrow_prefix, payouts)
        else:
            if self._escrow_prefix:
                del_prefix = getattr(self.bot.storage, "delete_game_escrows_by_prefix", None)
                if callable(del_prefix):
                    del_prefix(self._escrow_prefix)
            for gid, uid, amt in payouts:
                self.bot.storage.add_tadocoin(gid, uid, amt)
        self.is_closed = True
        for uid in pending_ids:
            self._cashed_out_ids.add(uid)
        if in_active_hand:
            for p in self.table.players:
                p.chips = p.chips + p.total_bet
                p.total_bet = 0
                p.street_bet = 0
            self.table.pot = 0
        self.stop()

    def _post_action_housekeeping(self) -> None:
        self._run_npc_turns()
        if self.table.phase == "SHOWDOWN":
            # チップが 2 人以上残っていなければ自動精算してテーブル終了
            survivors = [p for p in self.table.players if p.chips > 0]
            if len(survivors) < MIN_POKER_PLAYERS:
                self._close_and_cashout_all()
            else:
                try:
                    self._sync_table_escrows()
                    self._escrow_sync_dirty = False
                except Exception:
                    self._escrow_sync_dirty = True
                    logger.exception("ポーカーエスクロー同期に失敗しました（次回精算前に再同期します）。")
        self._build_controls()
        self._restart_turn_timer()

    def _build_controls(self) -> None:
        self.clear_items()

        if self.is_closed:
            return

        if self.table.phase == "SHOWDOWN":
            expected_hand = self.table.hand_number

            next_btn = discord.ui.Button(
                label="次のハンドへ",
                style=discord.ButtonStyle.success,
                row=0,
            )

            async def _next_cb(interaction: discord.Interaction, eh: int = expected_hand) -> None:
                await self._on_next_hand(interaction, expected_hand=eh)

            next_btn.callback = _next_cb
            self.add_item(next_btn)

            if not self.is_practice:
                cashout_btn = discord.ui.Button(
                    label="精算して抜ける",
                    style=discord.ButtonStyle.secondary,
                    row=0,
                )

                async def _cashout_cb(interaction: discord.Interaction, eh: int = expected_hand) -> None:
                    await self._on_cashout_leave(interaction, expected_hand=eh)

                cashout_btn.callback = _cashout_cb
                self.add_item(cashout_btn)

            close_btn = discord.ui.Button(
                label="練習を終了する" if self.is_practice else "テーブル解散（ホスト）",
                style=discord.ButtonStyle.danger,
                row=0,
            )

            async def _close_cb(interaction: discord.Interaction, eh: int = expected_hand) -> None:
                await self._on_host_close(interaction, expected_hand=eh)

            close_btn.callback = _close_cb
            self.add_item(close_btn)

            help_btn = discord.ui.Button(
                label="ルール・役一覧",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            help_btn.callback = self._on_help
            self.add_item(help_btn)
            return

        cp = self.table.current_player
        legal = (
            self.table.get_legal_actions(cp.user_id) if cp is not None else None
        )

        # Row 0: 手番アクション（遅延・異クライアント連打での誤実行を防ぐためハンド・フェーズ・手番シーケンスを束縛）
        if legal is not None:
            expected_hand = self.table.hand_number
            expected_phase = self.table.phase
            expected_turn_seq = self._turn_seq
            bound_check_call_action = "check" if legal.can_check else "call"

            async def _cb_check_or_call(interaction: discord.Interaction) -> None:
                await self.handle_player_action(
                    interaction,
                    bound_check_call_action,
                    expected_hand=expected_hand,
                    expected_phase=expected_phase,
                    expected_turn_seq=expected_turn_seq,
                )

            async def _cb_all_in(interaction: discord.Interaction) -> None:
                await self.handle_player_action(
                    interaction,
                    "all_in",
                    expected_hand=expected_hand,
                    expected_phase=expected_phase,
                    expected_turn_seq=expected_turn_seq,
                )

            async def _cb_fold(interaction: discord.Interaction) -> None:
                await self.handle_player_action(
                    interaction,
                    "fold",
                    expected_hand=expected_hand,
                    expected_phase=expected_phase,
                    expected_turn_seq=expected_turn_seq,
                )

            check_call_label = (
                "チェック" if legal.can_check else f"コール ({legal.to_call:,})"
            )
            check_call_btn = discord.ui.Button(
                label=check_call_label,
                style=discord.ButtonStyle.primary,
                row=0,
            )
            check_call_btn.callback = _cb_check_or_call
            self.add_item(check_call_btn)

            if legal.can_bet_or_raise:
                raise_label = "ベット" if self.table.current_bet == 0 else "レイズ"
                raise_btn = discord.ui.Button(
                    label=raise_label,
                    style=discord.ButtonStyle.success,
                    row=0,
                )
                raise_btn.callback = self._on_open_raise_modal
                self.add_item(raise_btn)

            if legal.can_all_in:
                all_in_btn = discord.ui.Button(
                    label=f"オールイン ({cp.chips:,})" if cp else "オールイン",
                    style=discord.ButtonStyle.danger,
                    row=0,
                )
                all_in_btn.callback = _cb_all_in
                self.add_item(all_in_btn)

            fold_btn = discord.ui.Button(
                label="フォールド",
                style=discord.ButtonStyle.secondary,
                row=0,
            )
            fold_btn.callback = _cb_fold
            self.add_item(fold_btn)

        # Row 1: 盤面を変更しない補助ボタン（誰がいつ押しても安全）
        hand_btn = discord.ui.Button(
            label="手札を見る",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        hand_btn.callback = self._on_view_hand
        self.add_item(hand_btn)

        help_btn = discord.ui.Button(
            label="ルール・役一覧",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        help_btn.callback = self._on_help
        self.add_item(help_btn)

    def build_embed(self) -> discord.Embed:
        phase_label = PHASE_LABELS.get(self.table.phase, self.table.phase)
        unit = "タドコイン" if self.is_real_tadocoin else "練習チップ"

        if self.is_closed:
            title = f"ポーカー終了（ハンド #{self.table.hand_number}）"
            color = discord.Color.dark_grey()
        elif self.table.phase == "SHOWDOWN":
            title = f"ショーダウン（ハンド #{self.table.hand_number}）"
            color = discord.Color.gold()
        else:
            title = f"ポーカー（ハンド #{self.table.hand_number} / {phase_label}）"
            color = discord.Color.green()

        embed = discord.Embed(title=title, color=color)

        board_cards = (
            " ".join(f"`{c.format_short()}`" for c in self.table.community_cards)
            if self.table.community_cards
            else "（まだ開かれていません）"
        )
        embed.add_field(name="場札（コミュニティカード）", value=board_cards, inline=False)
        embed.add_field(
            name="ポット合計", value=f"**{self.table.pot:,}** {unit}", inline=True
        )
        embed.add_field(
            name="現在のベット基準",
            value=f"**{self.table.current_bet:,}** {unit}",
            inline=True,
        )

        cp = self.table.current_player
        if cp is not None and not self.is_closed:
            embed.add_field(
                name="現在の手番（60秒以内）",
                value=_format_player_name(cp.user_id),
                inline=True,
            )

        player_lines: list[str] = []
        for idx, p in enumerate(self.table.players):
            dealer_mark = "[D] " if idx == self.table.dealer_idx else ""
            if p.folded:
                state = "フォールド"
            elif p.all_in:
                state = "オールイン"
            elif cp is not None and p.user_id == cp.user_id:
                state = "**手番**"
            elif p.chips == 0 and self.table.phase == "SHOWDOWN":
                state = "チップ0"
            else:
                state = "待機"

            bet_info = f" / 場: {p.street_bet:,}" if p.street_bet > 0 else ""
            reveal = ""
            if (
                self.table.phase == "SHOWDOWN"
                and self.table.last_result is not None
                and not self.table.last_result.won_by_fold
                and p.is_in_hand
            ):
                cards_str = " ".join(f"`{c.format_short()}`" for c in p.hole_cards)
                rank = self.table.last_result.hand_ranks.get(p.user_id)
                rank_name = rank.name_ja if rank is not None else ""
                reveal = f" — {cards_str} (**{rank_name}**)"

            player_lines.append(
                f"{dealer_mark}{_format_player_name(p.user_id)}: **{p.chips:,}** {unit}{bet_info} [{state}]{reveal}"
            )

        embed.add_field(
            name="参加プレイヤー",
            value="\n".join(player_lines) if player_lines else "なし",
            inline=False,
        )

        if self.table.phase == "SHOWDOWN" and self.table.last_result is not None:
            payout_lines = [
                f"{_format_player_name(uid)}: **+{amt:,}** {unit}"
                for uid, amt in self.table.last_result.total_payouts.items()
            ]
            if payout_lines:
                embed.add_field(
                    name="今回の獲得", value="\n".join(payout_lines), inline=False
                )

        if self.table.last_action_text:
            embed.set_footer(text=self.table.last_action_text)
        if self.is_closed:
            embed.description = "全プレイヤーの精算が完了し、テーブルを終了したゾ。"

        return embed

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        logger.exception("PokerTableView でエラーが発生したゾ: %s", error)
        msg = "ポーカーの処理中にエラーが発生したゾ。もう一度試してくれよな〜。"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except (discord.NotFound, discord.HTTPException, discord.RateLimited):
            pass

    async def handle_player_action(
        self,
        interaction: discord.Interaction,
        action: str,
        *,
        raise_to: int = 0,
        expected_hand: int | None = None,
        expected_phase: str | None = None,
        expected_turn_seq: int | None = None,
    ) -> None:
        if self._board_message is None and interaction.message is not None:
            self._board_message = interaction.message

        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        error_notice: tuple[str, str] | None = None
        embed: discord.Embed | None = None
        view_arg: discord.ui.View | None = None
        seq = 0
        trigger_resync = False
        async with self.lock:
            if self.is_closed or self.table.phase in ("WAITING", "SHOWDOWN"):
                error_notice = ("このハンドはすでに終了しているゾ。", "poker.ended_followup")
                trigger_resync = not self.is_closed
            elif (
                (expected_hand is not None and self.table.hand_number != expected_hand)
                or (expected_phase is not None and self.table.phase != expected_phase)
                or (expected_turn_seq is not None and self._turn_seq != expected_turn_seq)
            ):
                error_notice = (
                    "入力中に局面が進んだため、このベット／レイズはキャンセルされたゾ。もう一度操作してくれよな～",
                    "poker.stale_phase_followup",
                )
                trigger_resync = not self.is_closed
            else:
                cp = self.table.current_player
                if cp is None or interaction.user.id != cp.user_id:
                    who = f"<@{cp.user_id}>" if cp is not None else "他のプレイヤー"
                    error_notice = (f"今は {who} の手番だゾ。", "poker.wrong_turn_followup")
                else:
                    if action == "check_or_call":
                        legal = self.table.get_legal_actions(cp.user_id)
                        action = "check" if (legal and legal.can_check) else "call"
                    try:
                        self.table.apply_action(interaction.user.id, action, raise_to=raise_to)  # type: ignore[arg-type]
                    except ValueError as exc:
                        error_notice = (str(exc), "poker.invalid_action_followup")
                    else:
                        self._turn_seq += 1
                        self._post_action_housekeeping()
                        self._render_seq += 1
                        seq = self._render_seq
                        embed = self.build_embed()
                        view_arg = None if self.is_closed else self

        if error_notice is not None:
            if trigger_resync:
                self._schedule_resync()
            msg_text, ctx = error_notice
            await safe_discord_call(
                lambda: interaction.followup.send(msg_text, ephemeral=True),
                context=ctx,
            )
            return

        if embed is not None:
            await self._sync_board_message(interaction, embed, view_arg, target_seq=seq)

    async def _on_check_or_call(self, interaction: discord.Interaction) -> None:
        await self.handle_player_action(interaction, "check_or_call")

    async def _on_all_in(self, interaction: discord.Interaction) -> None:
        await self.handle_player_action(interaction, "all_in")

    async def _on_fold(self, interaction: discord.Interaction) -> None:
        await self.handle_player_action(interaction, "fold")

    async def _on_open_raise_modal(self, interaction: discord.Interaction) -> None:
        error_msg: str | None = None
        modal: PokerRaiseModal | None = None
        async with self.lock:
            if self.is_closed or self.table.phase in ("WAITING", "SHOWDOWN"):
                error_msg = "このハンドはすでに終了しているゾ。"
            else:
                cp = self.table.current_player
                if cp is None or interaction.user.id != cp.user_id:
                    who = f"<@{cp.user_id}>" if cp is not None else "他のプレイヤー"
                    error_msg = f"今は {who} の手番だゾ。"
                else:
                    legal = self.table.get_legal_actions(cp.user_id)
                    if legal is None or not legal.can_bet_or_raise:
                        error_msg = "今はベット / レイズできない状態だゾ。"
                    else:
                        is_bet = self.table.current_bet == 0
                        modal = PokerRaiseModal(
                            self,
                            legal.min_raise_to,
                            legal.max_raise_to,
                            is_bet,
                            expected_hand=self.table.hand_number,
                            expected_phase=self.table.phase,
                            expected_turn_seq=self._turn_seq,
                        )
        if error_msg is not None:
            try:
                await interaction.response.send_message(error_msg, ephemeral=True)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            return
        if modal is not None:
            try:
                await interaction.response.send_modal(modal)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass

    async def _on_view_hand(self, interaction: discord.Interaction) -> None:
        player = self.table.get_player(interaction.user.id)
        if player is None:
            await interaction.response.send_message(
                "このテーブルに参加していないゾ。", ephemeral=True
            )
            return
        if not player.hole_cards:
            await interaction.response.send_message(
                "まだ手札が配られていないゾ。", ephemeral=True
            )
            return
        cards_str = " ".join(f"`{c.format_short()}`" for c in player.hole_cards)
        current_rank = evaluate_best_hand(
            [*player.hole_cards, *self.table.community_cards]
        )
        status = "（フォールド済み）" if player.folded else ""
        await interaction.response.send_message(
            f"🃏 **あなたの手札** {status}\n{cards_str}\n現在の役: **{current_rank.name_ja}**",
            ephemeral=True,
        )

    async def _on_help(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(POKER_HELP_TEXT, ephemeral=True)

    async def _on_next_hand(
        self,
        interaction: discord.Interaction,
        *,
        expected_hand: int | None = None,
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        error_notice: tuple[str, str] | None = None
        close_err_msg: str | None = None
        embed: discord.Embed | None = None
        view_arg: discord.ui.View | None = None
        seq = 0
        async with self.lock:
            if (
                self.is_closed
                or self.table.phase != "SHOWDOWN"
                or (expected_hand is not None and self.table.hand_number != expected_hand)
            ):
                error_notice = ("今は次のハンドを開始できないゾ。", "poker.next_hand_invalid")
            elif self.table.get_player(interaction.user.id) is None:
                error_notice = ("このテーブルに参加していないゾ。", "poker.next_hand_not_member")
            else:
                if self._escrow_sync_dirty:
                    try:
                        self._sync_table_escrows()
                        self._escrow_sync_dirty = False
                    except Exception:
                        logger.exception("次ハンド開始前のポーカーエスクロー再同期に失敗しました。")
                        error_notice = (
                            "前回ハンドのチップ記録の保存に失敗したため次ハンドを開始できないゾ。少し待ってから再度試してくれよな～",
                            "poker.next_hand_escrow_sync_fail",
                        )
                if error_notice is None:
                  try:
                    self.table.start_hand()
                    self._turn_seq += 1
                    if self.table.get_player(self.host_id) is None and self.table.players:
                        self.host_id = self.table.players[0].user_id
                  except ValueError as exc:
                    self._close_and_cashout_all()
                    self._build_controls()
                    self._render_seq += 1
                    seq = self._render_seq
                    embed = self.build_embed()
                    view_arg = None
                    close_err_msg = str(exc)
                  else:
                    self._post_action_housekeeping()
                    self._render_seq += 1
                    seq = self._render_seq
                    embed = self.build_embed()
                    view_arg = None if self.is_closed else self

        if error_notice is not None:
            msg_text, ctx = error_notice
            await safe_discord_call(
                lambda: interaction.followup.send(msg_text, ephemeral=True),
                context=ctx,
            )
            return

        if embed is not None:
            await self._sync_board_message(interaction, embed, view_arg, target_seq=seq)
        if close_err_msg is not None:
            await safe_discord_call(
                lambda: interaction.followup.send(close_err_msg, ephemeral=True),
                context="poker.next_hand_err",
            )

    async def _on_cashout_leave(
        self,
        interaction: discord.Interaction,
        *,
        expected_hand: int | None = None,
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        error_notice: tuple[str, str] | None = None
        refund_chips = 0
        embed: discord.Embed | None = None
        view_arg: discord.ui.View | None = None
        seq = 0
        async with self.lock:
            if (
                self.is_closed
                or self.table.phase != "SHOWDOWN"
                or (expected_hand is not None and self.table.hand_number != expected_hand)
            ):
                error_notice = (
                    "精算離脱はハンド終了後（ショーダウン後）にできるゾ。",
                    "poker.cashout_invalid",
                )
            else:
                player = self.table.get_player(interaction.user.id)
                if player is None:
                    error_notice = ("このテーブルに参加していないゾ。", "poker.cashout_not_member")
                else:
                    refund_chips = player.chips
                    self._refund_player(player.user_id, refund_chips)
                    removed_idx = next(
                        (i for i, p in enumerate(self.table.players) if p.user_id == interaction.user.id),
                        None,
                    )
                    self.table.players = [
                        p for p in self.table.players if p.user_id != interaction.user.id
                    ]
                    if removed_idx is not None and self.table.players:
                        if removed_idx <= self.table.dealer_idx:
                            self.table.dealer_idx -= 1
                        self.table.dealer_idx %= len(self.table.players)
                    else:
                        self.table.dealer_idx = 0
                    self.table.last_action_text = f"<@{interaction.user.id}> が精算して離脱したゾ"

                    survivors = [p for p in self.table.players if p.chips > 0]
                    if len(survivors) < MIN_POKER_PLAYERS:
                        self._close_and_cashout_all()
                    else:
                        if interaction.user.id == self.host_id:
                            self.host_id = survivors[0].user_id
                            self.table.last_action_text += f"（ホスト権限を <@{self.host_id}> に引き継いだゾ）"
                        self._build_controls()

                    self._render_seq += 1
                    seq = self._render_seq
                    embed = self.build_embed()
                    view_arg = None if self.is_closed else self

        if error_notice is not None:
            msg_text, ctx = error_notice
            await safe_discord_call(
                lambda: interaction.followup.send(msg_text, ephemeral=True),
                context=ctx,
            )
            return

        if embed is not None:
            await self._sync_board_message(interaction, embed, view_arg, target_seq=seq)

        unit = "タドコイン" if self.is_real_tadocoin else "練習チップ"
        try:
            await interaction.followup.send(
                f"💰 **{refund_chips:,}** {unit} を精算してテーブルから抜けたゾ。",
                ephemeral=True,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited):
            pass

    async def _on_host_close(
        self,
        interaction: discord.Interaction,
        *,
        expected_hand: int | None = None,
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        error_notice: tuple[str, str] | None = None
        embed: discord.Embed | None = None
        seq = 0
        async with self.lock:
            if interaction.user.id != self.host_id:
                error_notice = ("テーブルを解散できるのはホストだけだゾ。", "poker.host_close_denied")
            elif self.is_closed:
                error_notice = ("このテーブルはすでに終了しているゾ。", "poker.host_close_already")
            elif self.table.phase not in ("WAITING", "SHOWDOWN") or (
                expected_hand is not None and self.table.hand_number != expected_hand
            ):
                error_notice = (
                    "ハンド進行中はテーブルを解散できないゾ。現在のハンドが終わってから解散してくれよな～",
                    "poker.host_close_mid_hand",
                )
            else:
                self._close_and_cashout_all()
                self._build_controls()
                self._render_seq += 1
                seq = self._render_seq
                embed = self.build_embed()

        if error_notice is not None:
            msg_text, ctx = error_notice
            await safe_discord_call(
                lambda: interaction.followup.send(msg_text, ephemeral=True),
                context=ctx,
            )
            return

        if embed is not None:
            await self._sync_board_message(interaction, embed, None, target_seq=seq)


class PokerLobbyView(discord.ui.View):
    """ポーカーの参加者募集ロビー View。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        host_id: int,
        buy_in: int,
        small_blind: int,
        escrow_prefix: str | None = None,
        host_escrow_registered: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.host_id = host_id
        self.buy_in = buy_in
        self.small_blind = small_blind
        self.players: list[int] = [host_id]
        self.lock = asyncio.Lock()
        self._edit_lock = asyncio.Lock()
        self._render_seq: int = 0
        self.is_closed = False
        self._lobby_message: discord.Message | None = None
        self._escrow_prefix = escrow_prefix or f"poker:{uuid.uuid4().hex[:12]}:"
        if self.buy_in > 0 and not host_escrow_registered:
            upsert = getattr(self.bot.storage, "upsert_game_escrow", None)
            if callable(upsert):
                upsert(
                    f"{self._escrow_prefix}{host_id}",
                    self.guild_id,
                    host_id,
                    self.buy_in,
                    "poker",
                )
        _ACTIVE_POKER_LOBBIES.add(self)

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

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        if isinstance(error, discord.NotFound) and getattr(error, "code", None) == 10062:
            return
        logger.exception("PokerLobbyView でエラーが発生しました。", exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "ポーカーロビーの処理中にエラーが発生したゾ。", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "ポーカーロビーの処理中にエラーが発生したゾ。", ephemeral=True
                )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited):
            pass

    def stop(self) -> None:
        _ACTIVE_POKER_LOBBIES.discard(self)
        super().stop()

    def _refund_single_player(self, user_id: int) -> bool:
        """参加者をロビーから除外し、未返金分を1回だけ返金する。"""
        if user_id not in self.players:
            return False
        self.players.remove(user_id)
        if self.is_real_tadocoin:
            refund_single = getattr(self.bot.storage, "refund_single_game_escrow", None)
            if callable(refund_single):
                refund_single(
                    f"{self._escrow_prefix}{user_id}",
                    self.guild_id,
                    user_id,
                    self.buy_in,
                )
            else:
                del_esc = getattr(self.bot.storage, "delete_game_escrow", None)
                if callable(del_esc):
                    del_esc(f"{self._escrow_prefix}{user_id}")
                self.bot.storage.add_tadocoin(self.guild_id, user_id, self.buy_in)
        return True

    def _refund_all_players(self) -> None:
        """ロビー内の全参加者を空にして1回だけ返金する（cog_unload 等との二重返金防止）。"""
        to_refund = list(self.players)
        self.players.clear()
        if self.is_real_tadocoin:
            settle = getattr(self.bot.storage, "settle_game_escrows", None)
            if callable(settle):
                settle(
                    self._escrow_prefix,
                    [(self.guild_id, uid, self.buy_in) for uid in to_refund],
                )
            else:
                del_prefix = getattr(self.bot.storage, "delete_game_escrows_by_prefix", None)
                if callable(del_prefix):
                    del_prefix(self._escrow_prefix)
                for uid in to_refund:
                    self.bot.storage.add_tadocoin(self.guild_id, uid, self.buy_in)

    @property
    def is_real_tadocoin(self) -> bool:
        return self.buy_in > 0

    def build_embed(self) -> discord.Embed:
        if self.is_real_tadocoin:
            fee_text = f"**{self.buy_in:,}** タドコイン"
        else:
            fee_text = f"無料（練習チップ **{FREE_PRACTICE_CHIPS:,}** 枚配布）"

        embed = discord.Embed(
            title="🃏 ポーカー（テキサスホールデム）参加者募集中！",
            description=(
                "「参加する」ボタンを押して席に着こう（提案）\n"
                "ホストが「ゲーム開始」を押すとスタートするゾ（2〜6人）。"
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(name="参加費（バイイン）", value=fee_text, inline=True)
        embed.add_field(
            name="ブラインド（SB / BB）",
            value=f"{self.small_blind:,} / {self.small_blind * 2:,}",
            inline=True,
        )
        member_lines = [
            f"{i}. <@{uid}>" + ("（ホスト）" if uid == self.host_id else "")
            for i, uid in enumerate(self.players, start=1)
        ]
        embed.add_field(
            name=f"参加者 ({len(self.players)} / {MAX_POKER_PLAYERS}人)",
            value="\n".join(member_lines),
            inline=False,
        )
        return embed

    @discord.ui.button(label="参加する", emoji="✋", style=discord.ButtonStyle.success)
    async def join_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        early_error: tuple[str, str] | None = None
        join_embed: discord.Embed | None = None
        target_seq = 0
        async with self.lock:
            self._lobby_message = interaction.message
            if self.is_closed:
                early_error = ("このロビーはすでに終了しているゾ。", "poker.lobby_closed")
            elif interaction.user.id in self.players:
                early_error = ("すでに参加しているゾ。", "poker.lobby_already")
            elif len(self.players) >= MAX_POKER_PLAYERS:
                early_error = (f"満席だゾ（最大 {MAX_POKER_PLAYERS} 人まで）。", "poker.lobby_full")
            else:
                if self.is_real_tadocoin:
                    spend_escrow = getattr(self.bot.storage, "try_spend_and_upsert_escrow", None)
                    if callable(spend_escrow):
                        ok, bal = spend_escrow(
                            self.guild_id,
                            interaction.user.id,
                            self.buy_in,
                            f"{self._escrow_prefix}{interaction.user.id}",
                            "poker",
                        )
                    else:
                        ok, bal = self.bot.storage.try_spend_tadocoin(
                            self.guild_id, interaction.user.id, self.buy_in
                        )
                        if ok:
                            upsert = getattr(self.bot.storage, "upsert_game_escrow", None)
                            if callable(upsert):
                                upsert(
                                    f"{self._escrow_prefix}{interaction.user.id}",
                                    self.guild_id,
                                    interaction.user.id,
                                    self.buy_in,
                                    "poker",
                                )
                    if not ok:
                        early_error = (
                            f"タドコインが足りないゾ！（必要: **{self.buy_in:,}** / 所持: **{bal:,}**）",
                            "poker.lobby_insufficient",
                        )
                if early_error is None:
                    self.players.append(interaction.user.id)
                    self._render_seq += 1
                    target_seq = self._render_seq
                    join_embed = self.build_embed()
        if early_error is not None:
            err_msg, err_ctx = early_error
            await safe_discord_call(
                lambda: interaction.followup.send(err_msg, ephemeral=True),
                context=err_ctx,
            )
            return

        rolled_back_single = False
        rolled_back_all = False
        resync_embed: discord.Embed | None = None
        resync_seq = 0
        try:
            async with self._edit_lock:
                if not self.is_closed and target_seq == self._render_seq:
                    await asyncio.wait_for(
                        interaction.edit_original_response(embed=join_embed, view=self),
                        timeout=15.0,
                    )
        except discord.NotFound as exc:
            async with self.lock:
                if not self.is_closed:
                    if getattr(exc, "code", None) == 10008:
                        self.is_closed = True
                        self._render_seq += 1
                        self._refund_all_players()
                        self.stop()
                        rolled_back_all = True
                    else:
                        rolled_back_single = self._refund_single_player(interaction.user.id)
                        if rolled_back_single and not self.is_closed:
                            self._render_seq += 1
                            resync_seq = self._render_seq
                            resync_embed = self.build_embed()
        except (discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            async with self.lock:
                if not self.is_closed:
                    rolled_back_single = self._refund_single_player(interaction.user.id)
                    if rolled_back_single and not self.is_closed:
                        self._render_seq += 1
                        resync_seq = self._render_seq
                        resync_embed = self.build_embed()

        if rolled_back_single:
            if self._lobby_message is not None and resync_embed is not None:
                async with self._edit_lock:
                    if not self.is_closed and resync_seq == self._render_seq:
                        await safe_discord_call(
                            lambda: self._lobby_message.edit(embed=resync_embed, view=self),  # type: ignore[union-attr]
                            context="poker.join_rollback_resync",
                        )
            notice = (
                "通信エラーにより参加を完了できなかったため、参加費を返金したゾ。もう一度試してくれよな～"
                if self.is_real_tadocoin
                else "通信エラーにより参加を完了できなかったゾ。もう一度試してくれよな～"
            )
            await safe_discord_call(
                lambda: interaction.followup.send(notice, ephemeral=True),
                context="poker.join_rollback_notify",
            )
        elif rolled_back_all:
            notice = (
                "ロビーメッセージが削除されていたため、参加を取り消し参加費を返金したゾ。"
                if self.is_real_tadocoin
                else "ロビーメッセージが削除されていたため、参加を取り消したゾ。"
            )
            await safe_discord_call(
                lambda: interaction.followup.send(notice, ephemeral=True),
                context="poker.join_rollback_all_notify",
            )

    @discord.ui.button(label="抜ける / 解散", emoji="🚪", style=discord.ButtonStyle.secondary)
    async def leave_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        early_error: tuple[str, str] | None = None
        host_closed_embed: discord.Embed | None = None
        leave_embed: discord.Embed | None = None
        lobby_msg: discord.Message | None = None
        target_seq = 0
        async with self.lock:
            self._lobby_message = interaction.message
            lobby_msg = self._lobby_message
            if self.is_closed:
                early_error = ("このロビーはすでに終了しているゾ。", "poker.leave_closed")
            elif interaction.user.id not in self.players:
                early_error = ("このロビーに参加していないゾ。", "poker.leave_not_member")
            elif interaction.user.id == self.host_id:
                self.is_closed = True
                self._render_seq += 1
                target_seq = self._render_seq
                self._refund_all_players()
                self.stop()
                host_closed_embed = discord.Embed(
                    title="🃏 ポーカー募集解散",
                    description="ホストが解散したため、参加費を全員に返金したゾ。"
                    if self.is_real_tadocoin
                    else "ホストが解散したゾ。",
                    color=discord.Color.dark_grey(),
                )
            else:
                self._refund_single_player(interaction.user.id)
                self._render_seq += 1
                target_seq = self._render_seq
                leave_embed = self.build_embed()
        if early_error is not None:
            err_msg, err_ctx = early_error
            await safe_discord_call(
                lambda: interaction.followup.send(err_msg, ephemeral=True),
                context=err_ctx,
            )
            return
        if host_closed_embed is not None:
            async with self._edit_lock:
                if target_seq == self._render_seq:
                    try:
                        await asyncio.wait_for(
                            interaction.edit_original_response(embed=host_closed_embed, view=None),
                            timeout=15.0,
                        )
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        if lobby_msg is not None and target_seq == self._render_seq:
                            await safe_discord_call(
                                lambda: lobby_msg.edit(embed=host_closed_embed, view=None),
                                context="poker.leave_host_fallback",
                            )
            return
        lobby_missing = False
        async with self._edit_lock:
            if not self.is_closed and target_seq == self._render_seq:
                try:
                    await asyncio.wait_for(
                        interaction.edit_original_response(embed=leave_embed, view=self),
                        timeout=15.0,
                    )
                except discord.NotFound as exc:
                    if getattr(exc, "code", None) == 10008:
                        lobby_missing = True
                    elif lobby_msg is not None and not self.is_closed and target_seq == self._render_seq:
                        try:
                            await retry_on_ratelimit(
                                lambda: lobby_msg.edit(embed=leave_embed, view=self),
                                context="poker.leave_fallback",
                            )
                        except discord.NotFound:
                            lobby_missing = True
                        except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            pass
                except (discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    if lobby_msg is not None and not self.is_closed and target_seq == self._render_seq:
                        try:
                            await retry_on_ratelimit(
                                lambda: lobby_msg.edit(embed=leave_embed, view=self),
                                context="poker.leave_fallback",
                            )
                        except discord.NotFound:
                            lobby_missing = True
                        except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            pass
        if lobby_missing:
            async with self.lock:
                if not self.is_closed:
                    self.is_closed = True
                    self._refund_all_players()
                    self.stop()

    @discord.ui.button(label="ゲーム開始", emoji="▶️", style=discord.ButtonStyle.primary)
    async def start_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        early_error: tuple[str, str] | None = None
        table_view: PokerTableView | None = None
        lobby_msg: discord.Message | None = None
        async with self.lock:
            self._lobby_message = interaction.message
            lobby_msg = self._lobby_message
            if self.is_closed:
                early_error = ("このロビーはすでに開始・終了しているゾ。", "poker.start_closed")
            elif interaction.user.id != self.host_id:
                early_error = ("ゲームを開始できるのはホストだけだゾ。", "poker.start_not_host")
            elif len(self.players) < MIN_POKER_PLAYERS:
                early_error = (f"ポーカーは {MIN_POKER_PLAYERS} 人以上いないと開始できないゾ！", "poker.start_too_few")
            else:
                starting_chips = (
                    self.buy_in if self.is_real_tadocoin else FREE_PRACTICE_CHIPS
                )
                table = PokerTable(
                    list(self.players),
                    starting_chips=starting_chips,
                    small_blind=self.small_blind,
                )
                table.start_hand()
                self.is_closed = True
                self._render_seq += 1
                self.players.clear()
                self.stop()
                table_view = PokerTableView(
                    self.bot,
                    self.guild_id,
                    self.host_id,
                    table,
                    is_real_tadocoin=self.is_real_tadocoin,
                    board_message=interaction.message,
                    escrow_prefix=self._escrow_prefix,
                )
        if early_error is not None:
            err_msg, err_ctx = early_error
            await safe_discord_call(
                lambda: interaction.followup.send(err_msg, ephemeral=True),
                context=err_ctx,
            )
            return
        assert table_view is not None
        async with table_view.lock:
            if table_view.is_closed or table_view.is_finished():
                return
            table_view._render_seq += 1
            init_seq = table_view._render_seq
            init_embed = table_view.build_embed()
        try:
            async with self._edit_lock:
                async with table_view._edit_lock:
                    if table_view.is_closed or init_seq != table_view._render_seq:
                        return
                    await asyncio.wait_for(
                        interaction.edit_original_response(
                            embed=init_embed, view=table_view
                        ),
                        timeout=15.0,
                    )
                    table_view._last_synced_seq = max(table_view._last_synced_seq, init_seq)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            async with table_view.lock:
                if not table_view.is_closed:
                    table_view._close_and_cashout_all()
                table_view._render_seq += 1
                abort_seq = table_view._render_seq
            abort_embed = discord.Embed(
                title="🃏 ポーカー開始中止",
                description="通信エラーによりゲーム開始を完了できなかったため、参加費を全員に返金したゾ。"
                if self.is_real_tadocoin
                else "通信エラーによりゲーム開始を完了できなかったゾ。",
                color=discord.Color.dark_grey(),
            )
            if lobby_msg is not None:
                async with self._edit_lock:
                    async with table_view._edit_lock:
                        if abort_seq == table_view._render_seq:
                            await safe_discord_call(
                                lambda: lobby_msg.edit(embed=abort_embed, view=None),
                                context="poker.start_abort_edit",
                            )

    @discord.ui.button(label="ルール・役一覧", emoji="📖", style=discord.ButtonStyle.secondary)
    async def help_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_message(POKER_HELP_TEXT, ephemeral=True)

    async def on_timeout(self) -> None:
        lobby_msg: discord.Message | None = None
        target_seq = 0
        async with self.lock:
            if self.is_closed:
                return
            self.is_closed = True
            self._render_seq += 1
            target_seq = self._render_seq
            self._refund_all_players()
            self.stop()
            lobby_msg = self._lobby_message
        if lobby_msg is not None:
            embed = discord.Embed(
                title="🃏 ポーカー募集終了",
                description="募集時間切れのため解散し、参加費を全員に返金したゾ。"
                if self.is_real_tadocoin
                else "募集時間切れのため解散したゾ。",
                color=discord.Color.dark_grey(),
            )
            async with self._edit_lock:
                if target_seq == self._render_seq:
                    try:
                        await asyncio.wait_for(
                            lobby_msg.edit(embed=embed, view=None),
                            timeout=15.0,
                        )
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass


class PokerModeSelectView(discord.ui.View):
    """ポーカーの対戦モード（対人戦 / 練習Bot）選択 View。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        host_id: int,
        buy_in: int,
        small_blind: int,
    ) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.host_id = host_id
        self.buy_in = buy_in
        self.small_blind = small_blind
        self._chosen = False
        _ACTIVE_POKER_AUX_VIEWS.add(self)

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

    @discord.ui.button(label="対人戦（募集）", style=discord.ButtonStyle.primary)
    async def pvp_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.host_id:
            await interaction.response.send_message(
                "コマンドを実行した本人のみ選択できるゾ。", ephemeral=True
            )
            return
        if self._chosen:
            await interaction.response.send_message(
                "すでに選択済みだゾ。", ephemeral=True
            )
            return
        if self.buy_in < self.small_blind * 2:
            await interaction.response.send_message(
                f"参加費（{self.buy_in:,}）はビッグブラインド（{self.small_blind * 2:,}）以上にしてくれよな〜。",
                ephemeral=True,
            )
            return
        escrow_prefix = f"poker:{uuid.uuid4().hex[:12]}:"
        spend_escrow = getattr(self.bot.storage, "try_spend_and_upsert_escrow", None)
        host_escrow_registered = False
        if callable(spend_escrow):
            ok, bal = spend_escrow(
                self.guild_id,
                self.host_id,
                self.buy_in,
                f"{escrow_prefix}{self.host_id}",
                "poker",
            )
            host_escrow_registered = ok
        else:
            ok, bal = self.bot.storage.try_spend_tadocoin(
                self.guild_id, self.host_id, self.buy_in
            )
        if not ok:
            await interaction.response.send_message(
                f"タドコインが足りないゾ！（必要: **{self.buy_in:,}** / 所持: **{bal:,}**）",
                ephemeral=True,
            )
            return
        self._chosen = True
        self.stop()
        lobby = PokerLobbyView(
            self.bot,
            self.guild_id,
            self.host_id,
            buy_in=self.buy_in,
            small_blind=self.small_blind,
            escrow_prefix=escrow_prefix,
            host_escrow_registered=host_escrow_registered,
        )
        lobby._lobby_message = interaction.message
        try:
            await interaction.response.edit_message(
                embed=lobby.build_embed(), view=lobby
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            async with lobby.lock:
                if not lobby.is_closed:
                    lobby.is_closed = True
                    lobby._refund_all_players()
                    lobby.stop()

    @discord.ui.button(label="1人練習（Bot相手・無料）", style=discord.ButtonStyle.success)
    async def practice_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.host_id:
            await interaction.response.send_message(
                "コマンドを実行した本人のみ選択できるゾ。", ephemeral=True
            )
            return
        if self._chosen:
            await interaction.response.send_message(
                "すでに選択済みだゾ。", ephemeral=True
            )
            return
        self._chosen = True
        self.stop()
        table = PokerTable(
            [self.host_id, NPC_BOT_ID],
            starting_chips=FREE_PRACTICE_CHIPS,
            small_blind=10,
        )
        table.start_hand()
        table_view = PokerTableView(
            self.bot,
            self.guild_id,
            self.host_id,
            table,
            is_real_tadocoin=False,
            is_practice=True,
            board_message=interaction.message,
        )
        try:
            await interaction.response.edit_message(
                embed=table_view.build_embed(), view=table_view
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            table_view.is_closed = True
            table_view.stop()


class PokerCog(commands.Cog):
    """マルチプレイ・ポーカーコマンドを提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot

    async def cog_unload(self) -> None:
        for aux_view in list(_ACTIVE_POKER_AUX_VIEWS):
            if getattr(aux_view, "bot", None) is self.bot:
                aux_view.stop()
        for lobby in list(_ACTIVE_POKER_LOBBIES):
            if lobby.bot is not self.bot:
                continue
            try:
                async with lobby.lock:
                    if lobby.is_closed:
                        continue
                    lobby.is_closed = True
                    lobby._refund_all_players()
                    lobby.stop()
            except Exception:
                logger.exception("ポーカーロビーのアンロード終了処理に失敗しました。")
        for table_view in list(_ACTIVE_POKER_TABLES):
            if table_view.bot is not self.bot:
                continue
            try:
                async with table_view.lock:
                    if table_view.is_closed:
                        continue
                    table_view._close_and_cashout_all()
            except Exception:
                logger.exception("ポーカーテーブルのアンロード終了処理に失敗しました。")

    @app_commands.command(
        name="poker",
        description="ポーカー（テキサスホールデム）を始めるゾ（対人戦 / 1人練習）",
    )
    @app_commands.describe(
        buy_in="対人戦の参加費（タドコイン。1以上）",
        small_blind="スモールブラインド額（ビッグブラインドはその2倍）",
    )
    @app_commands.guild_only()
    async def poker_cmd(
        self,
        interaction: discord.Interaction,
        buy_in: app_commands.Range[int, 1, 1_000_000] = 1000,
        small_blind: app_commands.Range[int, 1, 10_000] = 10,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return

        mode_view = PokerModeSelectView(
            self.bot,
            guild.id,
            interaction.user.id,
            buy_in=buy_in,
            small_blind=small_blind,
        )
        embed = discord.Embed(
            title="ポーカー（テキサスホールデム）",
            description=(
                "対戦モードを選択してくれよな～頼むよ～\n"
                f"・対人戦の参加費: **{buy_in:,}** タドコイン（SB: {small_blind:,} / BB: {small_blind * 2:,}）\n"
                "・1人練習: 無料（タドコインの消費・付与はありません）"
            ),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, view=mode_view)


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(PokerCog(bot))
