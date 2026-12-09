"""画像盤面＋合法手ドロップダウン操作の 8×8 オセロ Cog。"""

from __future__ import annotations

import asyncio
import io
import logging
import random
import uuid
import weakref

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.ratelimit import retry_on_ratelimit, safe_discord_call
from yajubot.storage import is_user_allowed_in_guild
from yajubot.othello_engine import (
    BLACK,
    WHITE,
    OthelloGame,
    coord_label,
    parse_coord_label,
    render_board_png,
)

logger = logging.getLogger(__name__)
_ACTIVE_OTHELLO_BOARDS: weakref.WeakSet[OthelloBoardView] = weakref.WeakSet()
_ACTIVE_OTHELLO_AUX_VIEWS: weakref.WeakSet[discord.ui.View] = weakref.WeakSet()
_ACTIVE_OTHELLO_LOBBIES: weakref.WeakSet[OthelloLobbyView] = weakref.WeakSet()

CPU_USER_ID = -1
MAX_SELECT_OPTIONS = 25
AI_DIFFICULTY_LABELS: dict[str, str] = {
    "easy": "かんたん",
    "normal": "ふつう",
    "hard": "むずかしい",
}


def _format_player(user_id: int) -> str:
    return "**AI**" if user_id == CPU_USER_ID else f"<@{user_id}>"


class OthelloMoveSelect(discord.ui.Select):
    """合法手を選択するドロップダウン。"""

    def __init__(
        self,
        board_view: OthelloBoardView,
        options: list[discord.SelectOption],
        placeholder: str,
        row: int,
        expected_turn_seq: int,
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            row=row,
        )
        self.board_view = board_view
        self.expected_turn_seq = expected_turn_seq

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.board_view.handle_move_select(
            interaction, self.values[0], expected_turn_seq=self.expected_turn_seq
        )


class _StaleBoardRender(Exception):
    """より新しい盤面描画が開始されたため旧編集リトライを中断するための内部例外。"""


class OthelloBoardView(discord.ui.View):
    """進行中のオセロ盤面 View（画像＋ドロップダウン操作）。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        game: OthelloGame,
        *,
        bet: int = 0,
        is_practice: bool = False,
        ai_difficulty: str = "normal",
        escrow_prefix: str | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id
        self.game = game
        self.bet = bet
        self.is_practice = is_practice
        self.ai_difficulty = ai_difficulty
        self._escrow_prefix = escrow_prefix
        self.lock = asyncio.Lock()
        self._edit_lock = asyncio.Lock()
        self._render_seq: int = 0
        self._last_synced_seq: int = 0
        self._resync_needed: bool = False
        self.last_note: str = "置きたいマスを下のドロップダウンから選んでくれよな〜"
        self._payout_done = False
        self._turn_seq: int = 0
        self._turn_timer_task: asyncio.Task[None] | None = None
        self._resync_task: asyncio.Task[None] | None = None
        self._board_message: discord.Message | None = None
        _ACTIVE_OTHELLO_BOARDS.add(self)

        self._run_cpu_turns()
        self._rebuild_controls()
        self._restart_turn_timer()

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
        if self.game.is_finished or self.game.is_aborted:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        expected_seq = self._turn_seq
        self._turn_timer_task = loop.create_task(self._turn_timeout_worker(expected_seq))

    async def _turn_timeout_worker(self, expected_seq: int) -> None:
        try:
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            return
        await self.on_timeout(expected_seq=expected_seq)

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
                    png_bytes = await asyncio.to_thread(render_board_png, self.game)
                    embed, _ = self.build_embed_and_file(png_bytes)
                    self._render_seq += 1
                    seq = self._render_seq
                    view_arg: discord.ui.View | None = (
                        None if (self.is_finished() or self.game.is_finished or self.game.is_aborted) else self
                    )
                sync_state = await self._sync_board_message(
                    None,
                    embed,
                    png_bytes,
                    view_arg,
                    target_seq=seq,
                    context="othello.board_resync",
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
            # 複数回再同期しても復旧不能な場合は無過失プレイヤーの敗北を防ぐため双方返金で安全中断
            async with self.lock:
                if not self.game.is_finished and not self.game.is_aborted:
                    self.game.is_aborted = True
                    self.game.aborted_by = None
                    self.last_note = "通信エラーにより盤面を更新できなかったため、対局を安全中断して賭け金を返金したゾ。"
                    self._settle_bets_if_needed()
                    self.stop()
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
        _ACTIVE_OTHELLO_BOARDS.discard(self)
        super().stop()

    def _abort_on_missing_message(self) -> None:
        """盤面メッセージ削除（10008等）検知時に即座に双方返金で中断・停止する。"""
        if not self.game.is_finished and not self.game.is_aborted:
            self.game.is_aborted = True
            self.game.aborted_by = None
            self.last_note = "盤面メッセージが削除されたため対局を中断し、賭け金を返金したゾ。"
            self._settle_bets_if_needed()
        self.stop()

    async def _sync_board_message(
        self,
        interaction: discord.Interaction | None,
        embed: discord.Embed,
        png_bytes: bytes,
        view_arg: discord.ui.View | None,
        *,
        target_seq: int,
        context: str = "othello.board_edit",
        schedule_retry: bool = True,
        max_attempts: int = 3,
        max_wait: float = 15.0,
    ) -> str:
        """盤面メッセージを順序保証付きで self.lock の外から更新し、メッセージ消失時は即中断返金する。"""
        message_missing = False
        synced = False
        async with self._edit_lock:
            if target_seq < self._render_seq:
                return "stale"
            if interaction is not None:
                try:
                    await asyncio.wait_for(
                        interaction.edit_original_response(
                            embed=embed,
                            attachments=[discord.File(io.BytesIO(png_bytes), filename="othello.png")],
                            view=view_arg,
                        ),
                        timeout=15.0,
                    )
                    synced = True
                except discord.NotFound as exc:
                    logger.warning("オセロ盤面の更新に失敗したゾ: %s", exc)
                    if getattr(exc, "code", None) == 10008:
                        message_missing = True
                except (discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError) as exc:
                    logger.warning("オセロ盤面の更新に失敗したゾ: %s", exc)

            if not synced and not message_missing and self._board_message is not None:
                async def _do_fb_edit() -> object:
                    if target_seq < self._render_seq:
                        raise _StaleBoardRender()
                    return await self._board_message.edit(  # type: ignore[union-attr]
                        embed=embed,
                        attachments=[
                            discord.File(io.BytesIO(png_bytes), filename="othello.png")
                        ],
                        view=view_arg,
                    )
                try:
                    await retry_on_ratelimit(
                        _do_fb_edit,
                        context=context,
                        max_attempts=max_attempts,
                        max_wait=max_wait,
                    )
                    synced = True
                except _StaleBoardRender:
                    return "stale"
                except discord.NotFound:
                    message_missing = True
                except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError) as fb_exc:
                    logger.warning("オセロ盤面のフォールバック更新に失敗したゾ: %s", fb_exc)

        if synced:
            self._last_synced_seq = max(self._last_synced_seq, target_seq)
            if self._last_synced_seq >= self._render_seq:
                self._resync_needed = False
                self._cancel_resync_task()
            return "synced"
        if message_missing:
            async with self.lock:
                self._abort_on_missing_message()
            return "failed"
        if schedule_retry and not self.game.is_finished and not self.game.is_aborted and not self.is_finished():
            self._schedule_resync()
        return "failed"

    async def on_timeout(self, *, expected_seq: int | None = None) -> None:
        embed: discord.Embed | None = None
        png_bytes: bytes | None = None
        seq = 0
        async with self.lock:
            if expected_seq is not None and self._turn_seq != expected_seq:
                return
            if not self.game.is_finished and not self.game.is_aborted:
                self.game.is_aborted = True
                if not self.is_practice:
                    if self._last_synced_seq < self._render_seq:
                        self.game.aborted_by = None
                        self.last_note = "盤面同期遅延により時間切れとなったため安全のため双方へ返金し対局を終了したゾ。"
                    else:
                        self.game.aborted_by = self.game.current_player_id
                        self.last_note = f"{_format_player(self.game.current_player_id)} が時間切れのため対局を終了したゾ。"
                else:
                    self.last_note = "時間切れのため対局を終了したゾ。"
                self._settle_bets_if_needed()
                self._render_seq += 1
                seq = self._render_seq
                self._rebuild_controls()
                png_bytes = await asyncio.to_thread(render_board_png, self.game)
                embed, _ = self.build_embed_and_file(png_bytes)
                self.stop()
            else:
                self.stop()
        if embed is not None and png_bytes is not None and self._board_message is not None:
            await self._sync_board_message(
                None,
                embed,
                png_bytes,
                None,
                target_seq=seq,
                context="othello.timeout_edit",
            )

    def _run_cpu_turns(self) -> None:
        if not self.is_practice or self.game.is_finished or self.game.is_aborted:
            return
        for _ in range(64):
            if (
                self.game.is_finished
                or self.game.is_aborted
                or self.game.current_player_id != CPU_USER_ID
            ):
                break
            r, c = self.game.choose_cpu_move(self.ai_difficulty)
            outcome = self.game.place_disc(r, c)
            self.last_note = f"AI が **{coord_label(r, c)}** に置きました（{outcome.flipped_count}枚返し）"
            if outcome.passed_opponent and not outcome.is_finished:
                self.last_note += "\nあなたに置ける場所がないため、AI の連続手番です。"

    def _settle_bets_if_needed(self) -> str:
        if self._payout_done:
            return getattr(self, "_payout_summary", "")
        if self.bet <= 0 or self.is_practice:
            return ""
        total_pot = self.bet * 2
        settle = getattr(self.bot.storage, "settle_game_escrows", None)

        def _commit_payouts(payouts: list[tuple[int, int, int]]) -> None:
            if self._escrow_prefix and callable(settle):
                settle(self._escrow_prefix, payouts)
            else:
                if self._escrow_prefix:
                    del_esc = getattr(self.bot.storage, "delete_game_escrows_by_prefix", None)
                    if callable(del_esc):
                        del_esc(self._escrow_prefix)
                for gid, uid, amt in payouts:
                    self.bot.storage.add_tadocoin(gid, uid, amt)
            self._payout_done = True

        if self.game.is_aborted and self.game.aborted_by is not None:
            winner_id = (
                self.game.white_user_id
                if self.game.aborted_by == self.game.black_user_id
                else self.game.black_user_id
            )
            _commit_payouts([(self.guild_id, winner_id, total_pot)])
            new_bal = self.bot.storage.get_tadocoin_balance(self.guild_id, winner_id)
            self._payout_summary = f"相手が投了・時間切れのため <@{winner_id}> に **+{total_pot:,}** タドコイン（所持: {new_bal:,}）"
            return self._payout_summary

        if self.game.is_aborted:
            _commit_payouts([
                (self.guild_id, self.game.black_user_id, self.bet),
                (self.guild_id, self.game.white_user_id, self.bet),
            ])
            self._payout_summary = "中断のため双方に賭け金を返金したゾ。"
            return self._payout_summary

        black_cnt, white_cnt = self.game.count_discs()
        if black_cnt > white_cnt:
            winner_id = self.game.black_user_id
            _commit_payouts([(self.guild_id, winner_id, total_pot)])
            new_bal = self.bot.storage.get_tadocoin_balance(self.guild_id, winner_id)
            self._payout_summary = f"勝者 <@{winner_id}> に **+{total_pot:,}** タドコイン（所持: {new_bal:,}）"
            return self._payout_summary
        if white_cnt > black_cnt:
            winner_id = self.game.white_user_id
            _commit_payouts([(self.guild_id, winner_id, total_pot)])
            new_bal = self.bot.storage.get_tadocoin_balance(self.guild_id, winner_id)
            self._payout_summary = f"勝者 <@{winner_id}> に **+{total_pot:,}** タドコイン（所持: {new_bal:,}）"
            return self._payout_summary

        _commit_payouts([
            (self.guild_id, self.game.black_user_id, self.bet),
            (self.guild_id, self.game.white_user_id, self.bet),
        ])
        self._payout_summary = f"引き分けのため双方に **{self.bet:,}** タドコインを返金したゾ。"
        return self._payout_summary

    def _rebuild_controls(self) -> None:
        self.clear_items()
        if self.game.is_finished or self.game.is_aborted:
            return

        legal = self.game.get_legal_moves()
        sorted_moves = sorted(legal.items(), key=lambda item: (item[0][0], item[0][1]))
        options = [
            discord.SelectOption(
                label=f"{coord_label(r, c)}（{len(flips)}枚返し）",
                value=coord_label(r, c),
            )
            for (r, c), flips in sorted_moves
        ]

        # 25個を超える場合は複数のドロップダウンに分割する（座標テキスト入力は使わない）
        chunks = [
            options[i : i + MAX_SELECT_OPTIONS]
            for i in range(0, len(options), MAX_SELECT_OPTIONS)
        ]
        for idx, chunk in enumerate(chunks[:2]):
            first_lbl = chunk[0].value
            last_lbl = chunk[-1].value
            placeholder = (
                f"石を置く場所を選択（{first_lbl}〜{last_lbl}）"
                if len(chunks) > 1
                else "石を置く場所を選択（黄・水色の丸）"
            )
            self.add_item(OthelloMoveSelect(self, chunk, placeholder, row=idx, expected_turn_seq=self._turn_seq))

        forfeit_row = min(4, len(chunks[:2]))
        forfeit_btn = discord.ui.Button(
            label="投了する",
            style=discord.ButtonStyle.danger,
            row=forfeit_row,
        )
        forfeit_btn.callback = self._on_forfeit
        self.add_item(forfeit_btn)

    def build_embed_and_file(
        self, png_bytes: bytes | None = None
    ) -> tuple[discord.Embed, discord.File]:
        black_cnt, white_cnt = self.game.count_discs()
        raw_png = png_bytes if png_bytes is not None else render_board_png(self.game)
        file = discord.File(io.BytesIO(raw_png), filename="othello.png")

        mode_tag = (
            f"AI対戦 / {AI_DIFFICULTY_LABELS.get(self.ai_difficulty, self.ai_difficulty)}"
            if self.is_practice
            else None
        )
        if self.game.is_aborted:
            title = f"オセロ 途中終了（{mode_tag}）" if mode_tag else "オセロ 途中終了"
            color = discord.Color.dark_grey()
        elif self.game.is_finished:
            if black_cnt > white_cnt:
                winner_text = f"黒 {_format_player(self.game.black_user_id)} の勝ち"
            elif white_cnt > black_cnt:
                winner_text = f"白 {_format_player(self.game.white_user_id)} の勝ち"
            else:
                winner_text = "引き分け"
            title = (
                f"オセロ終局（{mode_tag}） — {black_cnt} 対 {white_cnt}"
                if mode_tag
                else f"オセロ終局 — {black_cnt} 対 {white_cnt}"
            )
            color = discord.Color.gold()
            self.last_note = winner_text
        else:
            turn_stone = "黒" if self.game.current_turn == BLACK else "白"
            title = (
                f"オセロ（{mode_tag} / {turn_stone}の手番）"
                if mode_tag
                else f"オセロ（{turn_stone}の手番）"
            )
            color = discord.Color.green()

        embed = discord.Embed(title=title, description=self.last_note, color=color)
        embed.add_field(
            name="黒",
            value=f"{_format_player(self.game.black_user_id)}\n**{black_cnt}** 枚",
            inline=True,
        )
        embed.add_field(
            name="白",
            value=f"{_format_player(self.game.white_user_id)}\n**{white_cnt}** 枚",
            inline=True,
        )
        if not self.game.is_finished and not self.game.is_aborted:
            embed.add_field(
                name="現在の手番",
                value=_format_player(self.game.current_player_id),
                inline=True,
            )

        if self.game.is_finished or self.game.is_aborted:
            reward_text = self._settle_bets_if_needed()
            if reward_text:
                embed.add_field(name="精算", value=reward_text, inline=False)

        embed.set_image(url="attachment://othello.png")
        return embed, file

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        logger.exception("OthelloBoardView でエラーが発生したゾ: %s", error)
        msg = "オセロの処理中にエラーが発生したゾ。"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except (discord.NotFound, discord.HTTPException, discord.RateLimited):
            pass

    async def handle_move_select(
        self,
        interaction: discord.Interaction,
        coord_str: str,
        *,
        expected_turn_seq: int | None = None,
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        error_notice: tuple[str, str] | None = None
        embed: discord.Embed | None = None
        png_bytes: bytes | None = None
        view_arg: discord.ui.View | None = None
        seq = 0
        trigger_resync = False
        async with self.lock:
            if interaction.message is not None:
                self._board_message = interaction.message
            if expected_turn_seq is not None and self._turn_seq != expected_turn_seq:
                error_notice = (
                    "局面が進んだため、この選択はキャンセルされたゾ。最新の盤面から選び直してくれよな～",
                    "othello.stale_turn_followup",
                )
                trigger_resync = not self.game.is_finished and not self.game.is_aborted
            elif self.game.is_finished or self.game.is_aborted:
                error_notice = (
                    "この対局はすでに終了しているゾ。",
                    "othello.ended_followup",
                )
            elif interaction.user.id != self.game.current_player_id:
                error_notice = (
                    f"今は {_format_player(self.game.current_player_id)} の手番だゾ。",
                    "othello.wrong_turn_followup",
                )
            else:
                try:
                    r, c = parse_coord_label(coord_str)
                    outcome = self.game.place_disc(r, c)
                except ValueError as exc:
                    error_notice = (str(exc), "othello.invalid_move_followup")
                else:
                    self.last_note = f"<@{interaction.user.id}> が **{coord_str}** に置きました（{outcome.flipped_count}枚返し）"
                    if outcome.passed_opponent and not outcome.is_finished:
                        self.last_note += "\n相手に置ける場所がないためパスされました。"

                    self._turn_seq += 1
                    self._render_seq += 1
                    seq = self._render_seq
                    self._run_cpu_turns()
                    self._rebuild_controls()
                    ended = self.game.is_finished or self.game.is_aborted
                    if ended:
                        self._settle_bets_if_needed()
                        self.stop()
                    else:
                        self._restart_turn_timer()

                    png_bytes = await asyncio.to_thread(render_board_png, self.game)
                    embed, _ = self.build_embed_and_file(png_bytes)
                    ended_after = (
                        self.game.is_finished
                        or self.game.is_aborted
                        or self.is_finished()
                    )
                    view_arg = None if ended_after else self

        if error_notice is not None:
            if trigger_resync:
                self._schedule_resync()
            msg_text, ctx = error_notice
            await safe_discord_call(
                lambda: interaction.followup.send(msg_text, ephemeral=True),
                context=ctx,
            )
            return

        if embed is not None and png_bytes is not None:
            await self._sync_board_message(
                interaction,
                embed,
                png_bytes,
                view_arg,
                target_seq=seq,
                context="othello.board_edit",
            )

    async def _on_forfeit(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        error_notice: tuple[str, str] | None = None
        embed: discord.Embed | None = None
        png_bytes: bytes | None = None
        seq = 0
        async with self.lock:
            if interaction.message is not None:
                self._board_message = interaction.message
            if self.game.is_finished or self.game.is_aborted:
                error_notice = (
                    "この対局はすでに終了しているゾ。",
                    "othello.forfeit_ended",
                )
            elif self.game.color_of(interaction.user.id) is None:
                error_notice = (
                    "この対局のプレイヤーのみ投了できるゾ。",
                    "othello.forfeit_not_player",
                )
            else:
                self.game.is_aborted = True
                self.game.aborted_by = interaction.user.id
                self.last_note = f"<@{interaction.user.id}> が投了したゾ。"
                self._settle_bets_if_needed()
                self._render_seq += 1
                seq = self._render_seq
                self._rebuild_controls()
                self.stop()
                png_bytes = await asyncio.to_thread(render_board_png, self.game)
                embed, _ = self.build_embed_and_file(png_bytes)

        if error_notice is not None:
            msg_text, ctx = error_notice
            await safe_discord_call(
                lambda: interaction.followup.send(msg_text, ephemeral=True),
                context=ctx,
            )
            return

        if embed is not None and png_bytes is not None:
            await self._sync_board_message(
                interaction,
                embed,
                png_bytes,
                None,
                target_seq=seq,
                context="othello.forfeit_edit",
            )


class OthelloLobbyView(discord.ui.View):
    """オセロ対人戦の募集ロビー View。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        host_id: int,
        bet: int,
        *,
        escrow_prefix: str | None = None,
        host_escrow_registered: bool = False,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.host_id = host_id
        self.bet = bet
        self.players: list[int] = [host_id]
        self.lock = asyncio.Lock()
        self._edit_lock = asyncio.Lock()
        self._render_seq: int = 0
        self.is_closed = False
        self._lobby_message: discord.Message | None = None
        self._escrow_prefix = escrow_prefix or f"othello:{uuid.uuid4().hex[:12]}:"
        if self.bet > 0 and not host_escrow_registered:
            upsert = getattr(self.bot.storage, "upsert_game_escrow", None)
            if callable(upsert):
                upsert(
                    f"{self._escrow_prefix}{host_id}",
                    self.guild_id,
                    host_id,
                    self.bet,
                    "othello",
                )
        _ACTIVE_OTHELLO_LOBBIES.add(self)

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
        logger.exception("OthelloLobbyView でエラーが発生しました。", exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "オセロロビーの処理中にエラーが発生したゾ。", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "オセロロビーの処理中にエラーが発生したゾ。", ephemeral=True
                )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited):
            pass

    def stop(self) -> None:
        _ACTIVE_OTHELLO_LOBBIES.discard(self)
        super().stop()

    def _refund_single_player(self, user_id: int) -> bool:
        """参加者をロビーから除外し、未返金分を1回だけ返金する。"""
        if user_id not in self.players:
            return False
        self.players.remove(user_id)
        if self.bet > 0:
            refund_single = getattr(self.bot.storage, "refund_single_game_escrow", None)
            if callable(refund_single):
                refund_single(
                    f"{self._escrow_prefix}{user_id}",
                    self.guild_id,
                    user_id,
                    self.bet,
                )
            else:
                del_esc = getattr(self.bot.storage, "delete_game_escrow", None)
                if callable(del_esc):
                    del_esc(f"{self._escrow_prefix}{user_id}")
                self.bot.storage.add_tadocoin(self.guild_id, user_id, self.bet)
        return True

    def _refund_all_players(self) -> None:
        """ロビー内の全参加者を空にして1回だけ返金する（cog_unload 等との二重返金防止）。"""
        to_refund = list(self.players)
        self.players.clear()
        if self.bet > 0:
            settle = getattr(self.bot.storage, "settle_game_escrows", None)
            if callable(settle):
                settle(
                    self._escrow_prefix,
                    [(self.guild_id, uid, self.bet) for uid in to_refund],
                )
            else:
                del_prefix = getattr(self.bot.storage, "delete_game_escrows_by_prefix", None)
                if callable(del_prefix):
                    del_prefix(self._escrow_prefix)
                for uid in to_refund:
                    self.bot.storage.add_tadocoin(self.guild_id, uid, self.bet)

    def build_embed(self) -> discord.Embed:
        bet_text = f"**{self.bet:,}** タドコイン" if self.bet > 0 else "無料（賭けなし）"
        embed = discord.Embed(
            title="オセロ対戦相手募集中",
            description="「参加する」ボタンで2人目が揃ったら、ホストが「対局開始」を押してくれよな～頼むよ～",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="賭け金", value=bet_text, inline=True)
        member_lines = [
            f"{i}. <@{uid}>" + ("（ホスト）" if uid == self.host_id else "")
            for i, uid in enumerate(self.players, start=1)
        ]
        embed.add_field(
            name=f"参加者 ({len(self.players)} / 2人)",
            value="\n".join(member_lines),
            inline=False,
        )
        return embed

    @discord.ui.button(label="参加する", style=discord.ButtonStyle.success)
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
                early_error = ("このロビーはすでに終了しているゾ。", "othello.lobby_closed")
            elif interaction.user.id in self.players:
                early_error = ("すでに参加しているゾ。", "othello.lobby_already")
            elif len(self.players) >= 2:
                early_error = ("すでに満員（2人）だゾ。", "othello.lobby_full")
            else:
                if self.bet > 0:
                    spend_escrow = getattr(self.bot.storage, "try_spend_and_upsert_escrow", None)
                    if callable(spend_escrow):
                        ok, bal = spend_escrow(
                            self.guild_id,
                            interaction.user.id,
                            self.bet,
                            f"{self._escrow_prefix}{interaction.user.id}",
                            "othello",
                        )
                    else:
                        ok, bal = self.bot.storage.try_spend_tadocoin(
                            self.guild_id, interaction.user.id, self.bet
                        )
                        if ok:
                            upsert = getattr(self.bot.storage, "upsert_game_escrow", None)
                            if callable(upsert):
                                upsert(
                                    f"{self._escrow_prefix}{interaction.user.id}",
                                    self.guild_id,
                                    interaction.user.id,
                                    self.bet,
                                    "othello",
                                )
                    if not ok:
                        early_error = (
                            f"タドコインが足りないゾ！（必要: **{self.bet:,}** / 所持: **{bal:,}**）",
                            "othello.lobby_insufficient",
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
                            context="othello.join_rollback_resync",
                        )
            notice = (
                "通信エラーにより参加を完了できなかったため、賭け金を返金したゾ。もう一度試してくれよな～"
                if self.bet > 0
                else "通信エラーにより参加を完了できなかったゾ。もう一度試してくれよな～"
            )
            await safe_discord_call(
                lambda: interaction.followup.send(notice, ephemeral=True),
                context="othello.join_rollback_notify",
            )
        elif rolled_back_all:
            notice = (
                "ロビーメッセージが削除されていたため、参加を取り消し賭け金を返金したゾ。"
                if self.bet > 0
                else "ロビーメッセージが削除されていたため、参加を取り消したゾ。"
            )
            await safe_discord_call(
                lambda: interaction.followup.send(notice, ephemeral=True),
                context="othello.join_rollback_all_notify",
            )

    @discord.ui.button(label="抜ける / 解散", style=discord.ButtonStyle.secondary)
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
                early_error = ("このロビーはすでに終了しているゾ。", "othello.leave_closed")
            elif interaction.user.id not in self.players:
                early_error = ("このロビーに参加していないゾ。", "othello.leave_not_member")
            elif interaction.user.id == self.host_id:
                self.is_closed = True
                self._render_seq += 1
                target_seq = self._render_seq
                self._refund_all_players()
                self.stop()
                host_closed_embed = discord.Embed(
                    title="オセロ募集解散",
                    description="ホストが解散したゾ。",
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
                                context="othello.leave_host_fallback",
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
                                context="othello.leave_fallback",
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
                                context="othello.leave_fallback",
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
                title="オセロ募集終了",
                description="募集時間切れのため解散したゾ。"
                + ("（賭け金を返金したゾ）" if self.bet > 0 else ""),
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

    @discord.ui.button(label="対局開始", style=discord.ButtonStyle.primary)
    async def start_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        early_error: str | None = None
        board_view: OthelloBoardView | None = None
        game: OthelloGame | None = None
        lobby_msg: discord.Message | None = None
        async with self.lock:
            self._lobby_message = interaction.message
            lobby_msg = self._lobby_message
            if self.is_closed:
                early_error = "このロビーはすでに開始・終了しているゾ。"
            elif interaction.user.id != self.host_id:
                early_error = "対局を開始できるのはホストだけだゾ。"
            elif len(self.players) < 2:
                early_error = "対戦相手がまだ参加していないゾ！"
            else:
                p_list = list(self.players)
                random.shuffle(p_list)
                game = OthelloGame(black_user_id=p_list[0], white_user_id=p_list[1])
                self.is_closed = True
                self._render_seq += 1
                self.players.clear()
                self.stop()

                board_view = OthelloBoardView(
                    self.bot,
                    self.guild_id,
                    game,
                    bet=self.bet,
                    is_practice=False,
                    escrow_prefix=self._escrow_prefix,
                )
                board_view._board_message = interaction.message

        if early_error is not None:
            await safe_discord_call(
                lambda: interaction.followup.send(early_error, ephemeral=True),
                context="othello.start_early_error",
            )
            return

        assert board_view is not None and game is not None
        try:
            png_bytes = await asyncio.to_thread(render_board_png, game)
            async with board_view.lock:
                if board_view.game.is_aborted or board_view.is_finished():
                    return
                board_view._render_seq += 1
                init_seq = board_view._render_seq
                embed, file = board_view.build_embed_and_file(png_bytes)
            async with self._edit_lock:
                async with board_view._edit_lock:
                    if board_view.game.is_aborted or init_seq != board_view._render_seq:
                        return
                    await asyncio.wait_for(
                        interaction.edit_original_response(
                            embed=embed, attachments=[file], view=board_view
                        ),
                        timeout=15.0,
                    )
                    board_view._last_synced_seq = max(board_view._last_synced_seq, init_seq)
        except Exception:
            async with board_view.lock:
                if not board_view.game.is_finished and not board_view.game.is_aborted:
                    board_view.game.is_aborted = True
                    board_view.game.aborted_by = None
                board_view._settle_bets_if_needed()
                board_view._render_seq += 1
                abort_seq = board_view._render_seq
                board_view.stop()
            abort_embed = discord.Embed(
                title="オセロ対局中止",
                description="通信エラーにより対局開始を完了できなかったため、賭け金を返金したゾ。"
                if self.bet > 0
                else "通信エラーにより対局開始を完了できなかったゾ。",
                color=discord.Color.dark_grey(),
            )
            if lobby_msg is not None:
                async with self._edit_lock:
                    async with board_view._edit_lock:
                        if abort_seq == board_view._render_seq:
                            await safe_discord_call(
                                lambda: lobby_msg.edit(embed=abort_embed, view=None),
                                context="othello.start_abort_edit",
                            )


class OthelloModeSelectView(discord.ui.View):
    """オセロの対戦モード（対人戦 / AI対戦）選択 View。"""

    def __init__(
        self, bot: YajuBot, guild_id: int, host_id: int, bet: int
    ) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.host_id = host_id
        self.bet = bet
        self._chosen = False
        _ACTIVE_OTHELLO_AUX_VIEWS.add(self)

    def stop(self) -> None:
        _ACTIVE_OTHELLO_AUX_VIEWS.discard(self)
        super().stop()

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
        escrow_prefix = f"othello:{uuid.uuid4().hex[:12]}:"
        host_escrow_registered = False
        if self.bet > 0:
            atomic_spend = getattr(
                self.bot.storage, "try_spend_and_upsert_escrow", None
            )
            if callable(atomic_spend):
                ok, bal = atomic_spend(
                    self.guild_id,
                    self.host_id,
                    self.bet,
                    f"{escrow_prefix}{self.host_id}",
                    "othello",
                )
                host_escrow_registered = ok
            else:
                ok, bal = self.bot.storage.try_spend_tadocoin(
                    self.guild_id, self.host_id, self.bet
                )
            if not ok:
                await interaction.response.send_message(
                    f"タドコインが足りないゾ！（必要: **{self.bet:,}** / 所持: **{bal:,}**）",
                    ephemeral=True,
                )
                return
        self._chosen = True
        self.stop()
        lobby = OthelloLobbyView(
            self.bot,
            self.guild_id,
            self.host_id,
            bet=self.bet,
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

    @discord.ui.button(label="AI対戦", style=discord.ButtonStyle.success)
    async def ai_btn(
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
        view = OthelloAiDifficultyView(
            self.bot, self.guild_id, self.host_id, bet=self.bet
        )
        embed = discord.Embed(
            title="オセロ（AI対戦）",
            description=(
                "難易度を選択してくれよな～頼むよ～\n"
                "※ AI対戦ではタドコインの消費・付与はありないゾ。"
            ),
            color=discord.Color.blurple(),
        )
        try:
            await interaction.response.edit_message(embed=embed, view=view)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            view.stop()


class OthelloAiDifficultyView(discord.ui.View):
    """オセロ AI対戦の難易度選択 View。"""

    def __init__(
        self, bot: YajuBot, guild_id: int, host_id: int, *, bet: int = 0
    ) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.host_id = host_id
        self.bet = bet
        self._chosen = False
        _ACTIVE_OTHELLO_AUX_VIEWS.add(self)

    def stop(self) -> None:
        _ACTIVE_OTHELLO_AUX_VIEWS.discard(self)
        super().stop()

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

    async def _start_ai(
        self, interaction: discord.Interaction, difficulty: str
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
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        game = OthelloGame(black_user_id=self.host_id, white_user_id=CPU_USER_ID)
        board_view = OthelloBoardView(
            self.bot,
            self.guild_id,
            game,
            bet=0,
            is_practice=True,
            ai_difficulty=difficulty,
        )
        board_view._board_message = interaction.message
        png_bytes = await asyncio.to_thread(render_board_png, game)
        embed, file = board_view.build_embed_and_file(png_bytes)
        try:
            await interaction.edit_original_response(
                content=None, embed=embed, attachments=[file], view=board_view
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            board_view.stop()

    @discord.ui.button(label="かんたん", style=discord.ButtonStyle.success)
    async def easy_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._start_ai(interaction, "easy")

    @discord.ui.button(label="ふつう", style=discord.ButtonStyle.primary)
    async def normal_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._start_ai(interaction, "normal")

    @discord.ui.button(label="むずかしい", style=discord.ButtonStyle.danger)
    async def hard_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._start_ai(interaction, "hard")

    @discord.ui.button(label="戻る", style=discord.ButtonStyle.secondary)
    async def back_btn(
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
        mode_view = OthelloModeSelectView(
            self.bot, self.guild_id, self.host_id, self.bet
        )
        embed = discord.Embed(
            title="オセロ",
            description="対戦モードを選択してくれよな～頼むよ～",
            color=discord.Color.blurple(),
        )
        try:
            await interaction.response.edit_message(embed=embed, view=mode_view)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            mode_view.stop()


class OthelloCog(commands.Cog):
    """8×8 オセロコマンドを提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot

    async def cog_unload(self) -> None:
        for aux_view in list(_ACTIVE_OTHELLO_AUX_VIEWS):
            if getattr(aux_view, "bot", None) is self.bot:
                aux_view.stop()
        for lobby in list(_ACTIVE_OTHELLO_LOBBIES):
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
                logger.exception("オセロロビーのアンロード終了処理に失敗しました。")
        for board in list(_ACTIVE_OTHELLO_BOARDS):
            if board.bot is not self.bot:
                continue
            try:
                async with board.lock:
                    if board._payout_done:
                        board.stop()
                        continue
                    if not board.game.is_finished and not board.game.is_aborted:
                        board.game.is_aborted = True
                        board.game.aborted_by = None
                        board._settle_bets_if_needed()
                    board.stop()
            except Exception:
                logger.exception("オセロ対局のアンロード終了処理に失敗しました。")

    @app_commands.command(
        name="othello",
        description="画像盤面＋ドロップダウン操作の8×8オセロを始めるゾ（対人戦 / AI対戦）",
    )
    @app_commands.describe(bet="対人戦時に賭けるタドコイン（0 で無料対戦）")
    @app_commands.guild_only()
    async def othello_cmd(
        self,
        interaction: discord.Interaction,
        bet: app_commands.Range[int, 0, 1_000_000] = 0,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return

        mode_view = OthelloModeSelectView(
            self.bot, guild.id, interaction.user.id, bet=bet
        )
        bet_note = (
            f"（対人戦の賭け金: **{bet:,}** タドコイン）"
            if bet > 0
            else "（対人戦: 無料）"
        )
        embed = discord.Embed(
            title="オセロ",
            description=f"対戦モードを選択してくれよな～頼むよ～{bet_note}。",
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, view=mode_view)


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(OthelloCog(bot))
