"""サーバーのカスタム絵文字を使った神経衰弱ゲームを提供する Cog。"""

from __future__ import annotations

import asyncio
import random
import time
import weakref
from dataclasses import dataclass, field

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.ratelimit import retry_on_ratelimit, safe_discord_call
from yajubot.storage import ProxyStorage, is_user_allowed_in_guild

MULTIPLAYER_IDLE_TIMEOUT_SECONDS: float = 1800.0
MULTIPLAYER_TURN_TIMEOUT_SECONDS: float = 120.0
SHINKEI_REWARD_COOLDOWN_SECONDS: float = 180.0
SHINKEI_REWARD_COOLDOWN_KEY: str = "shinkei_reward"

_ACTIVE_SHINKEI_BOARDS: weakref.WeakSet[ShinkeiBoardView] = weakref.WeakSet()
_ACTIVE_SHINKEI_AUX_VIEWS: weakref.WeakSet[discord.ui.View] = weakref.WeakSet()


@dataclass(frozen=True, slots=True)
class ShinkeiRewardSpec:
    """難易度ごとの手数別タドコイン報酬設定。"""

    base_amount: int
    fast_moves: int
    normal_moves: int
    slow_moves: int


SHINKEI_REWARD_SPECS: dict[str, ShinkeiRewardSpec] = {
    "easy": ShinkeiRewardSpec(base_amount=100, fast_moves=14, normal_moves=19, slow_moves=23),
    "normal": ShinkeiRewardSpec(base_amount=160, fast_moves=18, normal_moves=23, slow_moves=27),
    "hard": ShinkeiRewardSpec(base_amount=280, fast_moves=25, normal_moves=29, slow_moves=35),
    "ikisugi": ShinkeiRewardSpec(base_amount=810, fast_moves=40, normal_moves=55, slow_moves=65),
    "super_ikisugi": ShinkeiRewardSpec(base_amount=1919, fast_moves=40, normal_moves=55, slow_moves=65),
}


PERFECT_CLEAR_REWARDS: dict[str, tuple[int, int]] = {
    # difficulty_key: (required_pairs, bonus_tadocoin)
    "easy": (6, 30000),
    "normal": (8, 81000),
    "hard": (12, 93150),
    "ikisugi": (12, 1919810),
    "super_ikisugi": (12, 3643640),
}


def calculate_shinkei_reward(difficulty_key: str, moves: int) -> tuple[int, str]:
    """クリア手数に応じたタドコイン獲得量と倍率ラベルを返す。"""
    spec = SHINKEI_REWARD_SPECS.get(difficulty_key)
    if spec is None:
        return 0, "対象外"
    perfect = PERFECT_CLEAR_REWARDS.get(difficulty_key)
    if perfect is not None and 0 < moves <= perfect[0]:
        return perfect[1], "ノーミス最短クリア！！！！！！！！！！！！！！！！！！！！！！！！！！ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？ハギャぎ！？"
    if moves <= spec.fast_moves:
        return (spec.base_amount * 3) // 2, "ハヤスギィ！1.5倍ボーナス"
    if moves <= spec.normal_moves:
        return spec.base_amount, "1.0倍"
    if moves <= spec.slow_moves:
        return spec.base_amount // 2, "0.5倍"
    return 0, "手数オーバー"


def apply_forced_shinkei_moves(game: ShinkeiGame, forced_result: str) -> None:
    """デバッグ用: 次回クリア時の手数を指定された結果ティアの値へすり替える。"""
    diff_key = game.difficulty.key
    spec = SHINKEI_REWARD_SPECS.get(diff_key)
    if forced_result == "perfect":
        game.moves = game.difficulty.required_pairs
    elif spec is not None:
        if forced_result == "fast":
            game.moves = spec.fast_moves
        elif forced_result == "normal":
            game.moves = spec.normal_moves
        elif forced_result == "slow":
            game.moves = spec.slow_moves
        elif forced_result == "over":
            game.moves = spec.slow_moves + 5


def _apply_shinkei_clear_rewards(
    storage: ProxyStorage,
    game: ShinkeiGame,
    elapsed_sec: float,
) -> str:
    """クリア時のタドコイン付与と自己ベスト記録を行い、表示用テキストを返す。"""
    reward, rate_label = calculate_shinkei_reward(game.difficulty.key, game.moves)
    lines: list[str] = []
    now_ts = time.time()
    get_cd = getattr(storage, "get_user_cooldown", None)
    set_cd = getattr(storage, "set_user_cooldown", None)

    def _remaining_cooldown(uid: int) -> int:
        if not callable(get_cd):
            return 0
        cd = get_cd(game.guild_id, uid, SHINKEI_REWARD_COOLDOWN_KEY)
        if cd is not None and cd[0] > now_ts:
            return max(1, int(cd[0] - now_ts))
        return 0

    atomic_grant = getattr(storage, "try_grant_cooldown_reward_atomic", None)

    def _grant_with_cooldown(uid: int, amount: int) -> tuple[bool, int]:
        if callable(atomic_grant):
            return atomic_grant(
                game.guild_id,
                uid,
                SHINKEI_REWARD_COOLDOWN_KEY,
                amount,
                now_ts + SHINKEI_REWARD_COOLDOWN_SECONDS,
                now_ts=now_ts,
            )
        rem = _remaining_cooldown(uid)
        if rem > 0:
            return False, rem
        new_bal = storage.add_tadocoin(game.guild_id, uid, amount)
        if callable(set_cd):
            set_cd(
                game.guild_id,
                uid,
                SHINKEI_REWARD_COOLDOWN_KEY,
                now_ts + SHINKEI_REWARD_COOLDOWN_SECONDS,
                amount,
            )
        return True, new_bal

    if not game.is_multiplayer:
        uid = game.players[0]
        is_best = storage.record_shinkei_clear(
            game.guild_id, game.difficulty.key, uid, elapsed_sec, game.moves
        )
        if reward > 0:
            granted, val = _grant_with_cooldown(uid, reward)
            if granted:
                lines.append(
                    f"<:tadocoin:1575197619569958942> **+{reward:,}** タドコイン獲得！（{rate_label} / 所持: **{val:,}**）"
                )
            else:
                lines.append(
                    f"⏳ クリア報酬クールダウン中のためタドコイン付与をスキップしたゾ（あと約 **{val}秒**）。"
                )
        if is_best:
            lines.append("🏆 **自己ベストタイム更新！**（`/leaderboard` に記録されたゾ）")
    else:
        max_score = max(game.scores.values(), default=0)
        winners = [uid for uid, s in game.scores.items() if s == max_score and s > 0]
        if reward > 0 and winners:
            losers = [uid for uid in game.players if uid not in winners]
            if losers:
                winner_pool = (reward * 3) // 4
                loser_pool = reward // 4
            else:
                winner_pool = reward
                loser_pool = 0
            winner_reward = winner_pool // len(winners)
            paid_winner_mentions: list[str] = []
            cooldown_mentions: list[str] = []
            if winner_reward > 0:
                for uid in winners:
                    granted, _ = _grant_with_cooldown(uid, winner_reward)
                    if granted:
                        paid_winner_mentions.append(f"<@{uid}>")
                    else:
                        cooldown_mentions.append(f"<@{uid}>")
                if paid_winner_mentions:
                    split_note = " / 同点山分け" if len(winners) > 1 else ""
                    lines.append(
                        f"<:tadocoin:1575197619569958942> 勝者 {' '.join(paid_winner_mentions)} に **+{winner_reward:,}** タドコイン！（{rate_label}{split_note}）"
                    )
            loser_reward = (loser_pool // len(losers)) if losers else 0
            if loser_reward > 0 and losers:
                paid_loser_mentions: list[str] = []
                for uid in losers:
                    granted, _ = _grant_with_cooldown(uid, loser_reward)
                    if granted:
                        paid_loser_mentions.append(f"<@{uid}>")
                    else:
                        cooldown_mentions.append(f"<@{uid}>")
                if paid_loser_mentions:
                    lines.append(
                        f"<:tadocoin:1575197619569958942> 敗者 {' '.join(paid_loser_mentions)} に **+{loser_reward:,}** タドコイン！"
                    )
            if cooldown_mentions:
                lines.append(
                    f"⏳ {' '.join(cooldown_mentions)} は報酬クールダウン中のためタドコイン付与をスキップしたゾ。"
                )
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class DifficultySpec:
    """神経衰弱の難易度定義。"""

    key: str
    label: str
    rows: int
    cols: int
    reveal_seconds: float
    shuffle_chance: float = 0.0
    forced_shuffle_interval: int = 0
    timeout_seconds: float = 900.0
    time_limit_sec: float | None = None

    @property
    def total_tiles(self) -> int:
        return self.rows * self.cols

    @property
    def has_center_empty(self) -> bool:
        return self.total_tiles % 2 == 1

    @property
    def center_index(self) -> int | None:
        return self.total_tiles // 2 if self.has_center_empty else None

    @property
    def required_pairs(self) -> int:
        return (self.total_tiles - (1 if self.has_center_empty else 0)) // 2


DIFFICULTIES: dict[str, DifficultySpec] = {
    "easy": DifficultySpec(
        key="easy",
        label="かんたん",
        rows=3,
        cols=4,
        reveal_seconds=2.5,
    ),
    "normal": DifficultySpec(
        key="normal",
        label="ふつう",
        rows=4,
        cols=4,
        reveal_seconds=2.0,
    ),
    "hard": DifficultySpec(
        key="hard",
        label="むずかしい",
        rows=5,
        cols=5,
        reveal_seconds=2.0,
    ),
    "ikisugi": DifficultySpec(
        key="ikisugi",
        label="ｲｷｽｷﾞｨ!ｲｸｩｲｸｲｸ...ｱｯﾊｯ､ﾝｱｯｰ!!!",
        rows=5,
        cols=5,
        reveal_seconds=0.8,
        shuffle_chance=0.1919,
    ),
    "super_ikisugi": DifficultySpec(
        key="super_ikisugi",
        label="超・ネクタイイキスギ",
        rows=5,
        cols=5,
        reveal_seconds=0.5,
        shuffle_chance=0.20,
        forced_shuffle_interval=7,
        timeout_seconds=240.0,
        time_limit_sec=240.0,
    ),
}


@dataclass(slots=True)
class CardState:
    """盤面上の1マスの状態。"""

    index: int
    emoji: discord.Emoji | None  # 中央空きマスは None
    matched_by: int | None = None  # 揃えたユーザーの ID
    is_center: bool = False


@dataclass(slots=True)
class ShinkeiGame:
    """神経衰弱1ゲーム分の状態管理。"""

    guild_id: int
    host_id: int
    difficulty: DifficultySpec
    players: list[int]
    cards: list[CardState]
    turn_index: int = 0
    first_pick: int | None = None
    second_pick: int | None = None
    is_busy: bool = False
    is_aborted: bool = False
    moves: int = 0
    scores: dict[int, int] = field(default_factory=dict)
    started_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started_as_multiplayer: bool | None = None
    turn_epoch: int = 0

    def __post_init__(self) -> None:
        if self.started_as_multiplayer is None:
            self.started_as_multiplayer = len(self.players) > 1

    @property
    def current_player_id(self) -> int:
        return self.players[self.turn_index]

    @property
    def is_multiplayer(self) -> bool:
        return bool(self.started_as_multiplayer)

    @property
    def has_time_limit(self) -> bool:
        return self.difficulty.time_limit_sec is not None

    @property
    def matched_pairs(self) -> int:
        return sum(1 for c in self.cards if c.matched_by is not None) // 2

    @property
    def is_finished(self) -> bool:
        return self.matched_pairs >= self.difficulty.required_pairs

    def advance_turn(self) -> None:
        self.turn_epoch += 1
        self.turn_index = (self.turn_index + 1) % len(self.players)

    def forfeit_player(self, user_id: int) -> str:
        """プレイヤーを途中閉廷/離脱させる。戻り値: 'not_in_game' | 'aborted' | 'forfeited'"""
        if user_id not in self.players:
            return "not_in_game"
        if len(self.players) <= 1:
            self.is_aborted = True
            self.turn_epoch += 1
            return "aborted"
        idx = self.players.index(user_id)
        self.players.pop(idx)
        self.scores.pop(user_id, None)
        if idx < self.turn_index:
            self.turn_index -= 1
        elif idx == self.turn_index:
            if self.first_pick is not None:
                if self.second_pick is None:
                    self.moves += 1
                self.maybe_apply_turn_shuffle()
            self.first_pick = None
            self.second_pick = None
            self.turn_index %= len(self.players)
            self.turn_epoch += 1
        return "forfeited"

    def maybe_apply_turn_shuffle(self) -> tuple[bool, bool]:
        """強制シャッフル・確率シャッフル条件を判定して適用し、(shuffled, is_forced) を返す。"""
        forced_interval = self.difficulty.forced_shuffle_interval
        is_forced = (
            forced_interval > 0
            and self.moves > 0
            and self.moves % forced_interval == 0
        )
        if is_forced or (
            self.difficulty.shuffle_chance > 0.0
            and random.random() < self.difficulty.shuffle_chance
        ):
            return self.shuffle_unmatched(), is_forced
        return False, False

    def shuffle_unmatched(self) -> bool:
        """まだ揃っていないカードの絵文字位置をシャッフルする。"""
        unmatched = [
            c for c in self.cards if not c.is_center and c.matched_by is None
        ]
        if len(unmatched) < 4:
            return False
        emojis = [c.emoji for c in unmatched]
        random.shuffle(emojis)
        for c, em in zip(unmatched, emojis):
            c.emoji = em
        return True


def create_shinkei_game(
    guild: discord.Guild, difficulty: DifficultySpec, players: list[int]
) -> ShinkeiGame:
    """サーバー絵文字から必要数を選び、指定難易度の盤面を生成する。"""
    usable_emojis = [e for e in guild.emojis if e.available]
    needed = difficulty.required_pairs
    if len(usable_emojis) < needed:
        raise ValueError(
            f"サーバーのカスタム絵文字が {needed} 種類未満のため「{difficulty.label}」を開始できないゾ（現在 {len(usable_emojis)} 種類）。"
        )

    chosen = random.sample(usable_emojis, needed)
    deck: list[discord.Emoji] = chosen * 2
    random.shuffle(deck)

    cards: list[CardState] = []
    deck_iter = iter(deck)
    center_idx = difficulty.center_index
    for idx in range(difficulty.total_tiles):
        if center_idx is not None and idx == center_idx:
            cards.append(CardState(index=idx, emoji=None, is_center=True))
        else:
            cards.append(CardState(index=idx, emoji=next(deck_iter)))

    scores = {uid: 0 for uid in players}
    return ShinkeiGame(
        guild_id=guild.id,
        host_id=players[0],
        difficulty=difficulty,
        players=list(players),
        cards=cards,
        scores=scores,
    )


class ShinkeiBoardView(discord.ui.View):
    """神経衰弱盤面 View。"""

    def __init__(
        self,
        game: ShinkeiGame,
        board_message: discord.Message | None = None,
        bot: YajuBot | None = None,
    ) -> None:
        limit_sec = (
            game.difficulty.time_limit_sec
            if game.difficulty.time_limit_sec is not None
            else game.difficulty.timeout_seconds
        )
        timeout = (
            game.difficulty.time_limit_sec
            if game.difficulty.time_limit_sec is not None
            else (
                MULTIPLAYER_IDLE_TIMEOUT_SECONDS
                if game.is_multiplayer
                else game.difficulty.timeout_seconds
            )
        )
        super().__init__(timeout=timeout)
        self.game = game
        self._bot = bot
        self._board_message: discord.Message | None = board_message
        self._deadline_unix: int = int(time.time() + limit_sec)
        self._deadline_task: asyncio.Task[None] | None = None
        self._turn_timer_task: asyncio.Task[None] | None = None
        self._turn_timer_seq: int = 0
        self._consecutive_timeouts: dict[int, int] = {}
        self._edit_lock = asyncio.Lock()
        self._render_seq: int = 0
        self._last_synced_seq: int = 0
        self._resync_needed: bool = False
        self._resync_task: asyncio.Task[None] | None = None
        self._card_buttons: dict[int, discord.ui.Button] = {}
        self._quit_button: discord.ui.Button | None = None
        _ACTIVE_SHINKEI_BOARDS.add(self)
        self._init_buttons()
        self._rebuild_buttons()
        if game.has_time_limit:
            self.ensure_deadline_timer()
        if game.is_multiplayer and len(game.players) > 1:
            self._restart_turn_timer()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        storage = getattr(self._bot or interaction.client, "storage", None)
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, storage, interaction.guild_id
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
        if (
            self.game.is_finished
            or self.game.is_aborted
            or not self.game.is_multiplayer
            or len(self.game.players) <= 1
        ):
            return
        self._turn_timer_seq += 1
        expected_seq = self._turn_timer_seq
        expected_player_id = self.game.current_player_id
        try:
            loop = asyncio.get_running_loop()
            self._turn_timer_task = loop.create_task(
                self._turn_timeout_worker(expected_seq, expected_player_id)
            )
        except RuntimeError:
            pass

    async def _turn_timeout_worker(
        self, expected_seq: int, expected_player_id: int
    ) -> None:
        try:
            await asyncio.sleep(MULTIPLAYER_TURN_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return

        embed: discord.Embed | None = None
        render_seq = 0
        async with self.game.lock:
            if (
                self.game.is_finished
                or self.game.is_aborted
                or not self.game.is_multiplayer
                or len(self.game.players) <= 1
                or self.game.is_busy
                or self._turn_timer_seq != expected_seq
                or self.game.current_player_id != expected_player_id
            ):
                return
            had_first_pick = self.game.first_pick is not None
            self.game.first_pick = None
            self.game.second_pick = None
            shuffled_on_timeout = False
            if had_first_pick:
                self.game.moves += 1
                forced_interval = self.game.difficulty.forced_shuffle_interval
                if (
                    forced_interval > 0
                    and self.game.moves % forced_interval == 0
                ):
                    shuffled_on_timeout = self.game.shuffle_unmatched()
                elif (
                    self.game.difficulty.shuffle_chance > 0
                    and random.random() < self.game.difficulty.shuffle_chance
                ):
                    shuffled_on_timeout = self.game.shuffle_unmatched()
            count = self._consecutive_timeouts.get(expected_player_id, 0) + 1
            self._consecutive_timeouts[expected_player_id] = count
            if count >= 2:
                self._consecutive_timeouts.pop(expected_player_id, None)
                outcome = self.game.forfeit_player(expected_player_id)
                if outcome == "aborted":
                    self.stop()
                    note = f"⏰ <@{expected_player_id}> が2回連続で時間切れのため自動離脱し、ゲームを終了したゾ。"
                elif len(self.game.players) <= 1:
                    self._cancel_turn_timer()
                    self.ensure_deadline_timer()
                    limit_suffix = "（制限時間あり）" if self.game.has_time_limit else ""
                    note = f"⏰ <@{expected_player_id}> が2回連続で時間切れのため自動離脱したゾ。残り1人のためソロ続行{limit_suffix}だゾ！"
                else:
                    self._restart_turn_timer()
                    note = f"⏰ <@{expected_player_id}> が2回連続で時間切れのため自動離脱したゾ。次は <@{self.game.current_player_id}> の手番だゾ！"
            else:
                self.game.advance_turn()
                self._restart_turn_timer()
                note = f"⏰ <@{expected_player_id}> が時間切れのため手番をスキップしたゾ。次は <@{self.game.current_player_id}> の手番だゾ！（次回時間切れで自動離脱）"
            if shuffled_on_timeout:
                note = "🌪️ **時間切れペナルティで未取得カードがシャッフルされたゾ！**\n" + note
            self._rebuild_buttons()
            self._render_seq += 1
            render_seq = self._render_seq
            embed = self.build_embed(note)

        if embed is not None:
            await self._sync_board_message(None, embed, target_seq=render_seq)

    def stop(self) -> None:
        current = asyncio.current_task()
        if (
            self._deadline_task is not None
            and not self._deadline_task.done()
            and self._deadline_task is not current
        ):
            self._deadline_task.cancel()
        self._cancel_turn_timer()
        self._cancel_resync_task()
        _ACTIVE_SHINKEI_BOARDS.discard(self)
        super().stop()

    def ensure_deadline_timer(self) -> None:
        """制限時間付き難易度でゲーム全体の制限時間タイマーを有効化する。"""
        if not self.game.has_time_limit:
            return
        limit_sec = (
            self.game.difficulty.time_limit_sec
            if self.game.difficulty.time_limit_sec is not None
            else self.game.difficulty.timeout_seconds
        )
        remaining = max(
            0.0,
            limit_sec - (time.monotonic() - self.game.started_at),
        )
        self._deadline_unix = int(time.time() + remaining)
        self.timeout = limit_sec
        if self._deadline_task is not None and not self._deadline_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._deadline_task = loop.create_task(self._wait_for_deadline(remaining))
        except RuntimeError:
            pass

    async def _wait_for_deadline(self, delay: float | None = None) -> None:
        try:
            wait_seconds = (
                self.game.difficulty.timeout_seconds
                if delay is None
                else max(0.0, delay)
            )
            await asyncio.sleep(wait_seconds)
            await self._expire_game("**時間制限でゲームが終わっちゃっ...たぁ！**\n「みんな、時間制限なんかやめよう！馬鹿らしいよ！」\n「おい！みんな見てみろよ！ラブアンドピース！（パッチギ）」\n-# 「アーイク、アァ、アァ、アァ…」\n## 「終わり！閉廷！以上！皆解散！」")
        except asyncio.CancelledError:
            pass

    async def on_timeout(self) -> None:
        await self._expire_game("**時間制限でゲームが終わっちゃっ...たぁ！**\n「みんな、時間制限なんかやめよう！馬鹿らしいよ！」\n「おい！みんな見てみろよ！ラブアンドピース！（パッチギ）」\n-# 「アーイク、アァ、アァ、アァ…」\n## 「終わり！閉廷！以上！皆解散！」")

    async def _abort_on_missing_message(self) -> None:
        async with self.game.lock:
            if self.game.is_finished or self.game.is_aborted:
                return
            self.game.is_aborted = True
            self.game.is_busy = False
            self.stop()

    def _cancel_resync_task(self) -> None:
        task = getattr(self, "_resync_task", None)
        if task is not None and not task.done():
            if task is not asyncio.current_task():
                task.cancel()
        self._resync_task = None

    def _schedule_resync(self) -> None:
        if self._board_message is None:
            return
        self._resync_needed = True
        task = getattr(self, "_resync_task", None)
        if task is not None and not task.done():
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
                async with self.game.lock:
                    if self._board_message is None:
                        return
                    self._rebuild_buttons()
                    self._render_seq += 1
                    seq = self._render_seq
                    embed = getattr(self, "_last_rendered_embed", None) or self.build_embed()
                    view_arg: discord.ui.View | None = (
                        None if self.game.is_aborted else self
                    )
                ok = await self._sync_board_message(
                    None,
                    embed,
                    target_seq=seq,
                    schedule_retry=False,
                    max_attempts=2,
                    max_wait=5.0,
                    view_override=view_arg,
                )
                last_synced = getattr(self, "_last_synced_seq", 0)
                if last_synced >= seq:
                    return
                if ok:
                    stale_retries += 1
                    if stale_retries >= 5:
                        if last_synced >= self._render_seq:
                            return
                        stale_retries = 0
                    continue
                stale_retries = 0
                fail_idx += 1
        except asyncio.CancelledError:
            return
        finally:
            if getattr(self, "_resync_task", None) is asyncio.current_task():
                self._resync_task = None
                if getattr(self, "_resync_needed", False) and getattr(self, "_last_synced_seq", 0) < self._render_seq:
                    self._schedule_resync()

    async def _sync_board_message(
        self,
        interaction: discord.Interaction | None,
        embed: discord.Embed,
        *,
        target_seq: int | None = None,
        schedule_retry: bool = True,
        max_attempts: int = 3,
        max_wait: float = 15.0,
        view_override: object = ...,
    ) -> bool:
        """盤面メッセージをレート制限リトライ付きで安全に更新する。"""
        effective_view: discord.ui.View | None = (
            self if view_override is ... else view_override  # type: ignore[assignment]
        )
        missing_message = False
        synced = False

        class _StaleShinkeiRender(Exception):
            pass

        async with self._edit_lock:
            if target_seq is not None and target_seq < self._render_seq:
                return True
            if getattr(self, "_last_rendered_embed", None) is None:
                self._last_rendered_embed = embed
            if interaction is not None and interaction.response.is_done():
                async def _do_orig_edit() -> object:
                    if target_seq is not None and target_seq < self._render_seq:
                        raise _StaleShinkeiRender()
                    return await interaction.edit_original_response(
                        embed=embed, view=effective_view
                    )
                try:
                    await retry_on_ratelimit(
                        _do_orig_edit,
                        context="shinkei.edit_original_response",
                        max_attempts=max_attempts,
                        max_wait=max_wait,
                    )
                    synced = True
                except _StaleShinkeiRender:
                    return True
                except discord.NotFound as exc:
                    if getattr(exc, "code", None) == 10008:
                        missing_message = True
                except (
                    discord.Forbidden,
                    discord.RateLimited,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    pass
            if not synced and not missing_message and self._board_message is not None:
                async def _do_fb_edit() -> object:
                    if target_seq is not None and target_seq < self._render_seq:
                        raise _StaleShinkeiRender()
                    return await self._board_message.edit(embed=embed, view=effective_view)  # type: ignore[union-attr]
                try:
                    await retry_on_ratelimit(
                        _do_fb_edit,
                        context="shinkei.board_message.edit",
                        max_attempts=max_attempts,
                        max_wait=max_wait,
                    )
                    synced = True
                except _StaleShinkeiRender:
                    return True
                except discord.NotFound:
                    missing_message = True
                except (
                    discord.Forbidden,
                    discord.RateLimited,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    pass
        if synced:
            if target_seq is not None:
                self._last_synced_seq = max(getattr(self, "_last_synced_seq", 0), target_seq)
            if target_seq is None or getattr(self, "_last_synced_seq", 0) >= self._render_seq:
                self._resync_needed = False
                self._cancel_resync_task()
            return True
        if missing_message:
            await self._abort_on_missing_message()
            return False
        if schedule_retry and not self.game.is_finished and not self.game.is_aborted and not self.is_finished():
            self._schedule_resync()
        return False

    async def _expire_game(self, reason: str) -> None:
        async with self.game.lock:
            if self.game.is_finished or self.game.is_aborted:
                return
            self.game.is_aborted = True
            self.game.is_busy = False
            self._rebuild_buttons()
            self._render_seq += 1
            seq = self._render_seq
            expire_embed = self.build_embed(reason)
            self.stop()
        await self._sync_board_message(None, expire_embed, target_seq=seq)

    def _init_buttons(self) -> None:
        cols = self.game.difficulty.cols
        for card in self.game.cards:
            row = card.index // cols
            btn = discord.ui.Button(
                label="⠀❓⠀",
                style=discord.ButtonStyle.secondary,
                custom_id=f"shinkei:card:{card.index}",
                row=row,
            )
            if card.is_center:
                btn.callback = self._handle_quit_click
            else:
                btn.callback = self._make_card_callback(card.index)
            self._card_buttons[card.index] = btn
            self.add_item(btn)

        if self.game.difficulty.rows < 5:
            quit_btn = discord.ui.Button(
                label="閉廷",
                emoji="🏳️",
                style=discord.ButtonStyle.danger,
                custom_id="shinkei:quit",
                row=self.game.difficulty.rows,
            )
            quit_btn.callback = self._handle_quit_click
            self._quit_button = quit_btn
            self.add_item(quit_btn)

    def _rebuild_buttons(self) -> None:
        ended = self.game.is_finished or self.game.is_aborted
        for card in self.game.cards:
            btn = self._card_buttons[card.index]
            if card.is_center:
                if ended:
                    btn.emoji = None
                    btn.label = "⠀・⠀"
                    btn.style = discord.ButtonStyle.secondary
                    btn.disabled = True
                else:
                    btn.emoji = "🏳️"
                    btn.label = "⠀"
                    btn.style = discord.ButtonStyle.danger
                    btn.disabled = False
            elif card.matched_by is not None:
                btn.emoji = card.emoji
                btn.label = "⠀"
                btn.style = discord.ButtonStyle.success
                btn.disabled = False
            elif card.index in (self.game.first_pick, self.game.second_pick):
                btn.emoji = card.emoji
                btn.label = "⠀"
                btn.style = discord.ButtonStyle.primary
                btn.disabled = False
            else:
                btn.emoji = None
                btn.label = "⠀❓⠀"
                btn.style = discord.ButtonStyle.secondary
                # is_busy 中もボタン自体は有効のままにし、通信失敗で全ボタン無効のまま詰むのを防ぐ
                btn.disabled = ended

        if self._quit_button is not None:
            self._quit_button.disabled = ended

    def _make_card_callback(self, card_index: int):
        async def callback(interaction: discord.Interaction) -> None:
            await self._handle_card_click(interaction, card_index)

        return callback

    def build_embed(
        self, status_note: str | None = None, *, reward_note: str | None = None
    ) -> discord.Embed:
        diff = self.game.difficulty
        if self.game.is_aborted:
            prefix = f"{status_note}\n" if status_note else "ゲームが途中閉廷されました。"
            embed = discord.Embed(
                title=f"神経衰弱 閉廷（{diff.label}）",
                description=f"{prefix}（獲得ペア: **{self.game.matched_pairs} / {diff.required_pairs}** / 手数: **{self.game.moves}手**）",
                color=discord.Color.dark_grey(),
            )
            self._last_rendered_embed = embed
            return embed
        if self.game.is_finished:
            elapsed = time.monotonic() - self.game.started_at
            embed = discord.Embed(
                title=f"やったぜ。（{diff.label}）",
                description=f"全 {diff.required_pairs} ペアを揃えた！（総手数: **{self.game.moves}手** / タイム: **{elapsed:.1f}秒**）",
                color=discord.Color.gold(),
            )
            if self.game.is_multiplayer:
                ranking = sorted(
                    self.game.scores.items(), key=lambda x: x[1], reverse=True
                )
                rank_lines = [
                    f"{i}. <@{uid}>: **{score}ペア**"
                    for i, (uid, score) in enumerate(ranking, start=1)
                ]
                embed.add_field(
                    name="最終スコア", value="\n".join(rank_lines), inline=False
                )
            if reward_note:
                embed.add_field(
                    name="報酬・記録", value=reward_note, inline=False
                )
            self._last_rendered_embed = embed
            return embed

        embed = discord.Embed(
            title=f"🃏 神経衰弱（{diff.rows}×{diff.cols} / {diff.label}）",
            description=status_note or "カードを2枚めくって同じ絵文字を揃えなきゃ（使命感）",
            color=(
                discord.Color.red()
                if diff.key in ("ikisugi", "super_ikisugi")
                else discord.Color.blurple()
            ),
        )
        embed.add_field(
            name="進捗",
            value=f"{self.game.matched_pairs} / {diff.required_pairs} ペア（{self.game.moves}手）",
            inline=True,
        )
        if diff.key == "super_ikisugi" and self.game.has_time_limit:
            embed.add_field(
                name="制限時間",
                value=f"<t:{self._deadline_unix}:T>（<t:{self._deadline_unix}:R>）",
                inline=True,
            )
        if self.game.is_multiplayer:
            embed.add_field(
                name="現在の手番",
                value=f"<@{self.game.current_player_id}>",
                inline=True,
            )
            score_text = " / ".join(
                f"<@{uid}>: **{self.game.scores.get(uid, 0)}**"
                for uid in self.game.players
            )
            embed.add_field(name="獲得ペア数", value=score_text, inline=False)
        else:
            embed.add_field(
                name="プレイヤー",
                value=f"<@{self.game.current_player_id}>",
                inline=True,
            )
        self._last_rendered_embed = embed
        return embed

    async def _handle_quit_click(self, interaction: discord.Interaction) -> None:
        if self.game.is_finished or self.game.is_aborted:
            await interaction.response.defer()
            return
        if interaction.user.id not in self.game.players:
            await interaction.response.send_message(
                "このゲームに参加していないゾ。", ephemeral=True
            )
            return
        msg = (
            "このゲームを途中閉廷やっちゃうよ！？やっちゃうよ！？"
            if len(self.game.players) <= 1
            else "ゲームから途中離脱やっちゃうよ！？やっちゃうよ！？"
        )
        confirm_view = ShinkeiQuitConfirmView(self, interaction.message)
        await interaction.response.send_message(msg, view=confirm_view, ephemeral=True)

    async def _safe_defer(self, interaction: discord.Interaction) -> bool:
        if interaction.response.is_done():
            return True
        try:
            await interaction.response.defer()
            return True
        except (
            discord.NotFound,
            discord.RateLimited,
            discord.HTTPException,
            aiohttp.ClientError,
            TimeoutError,
        ):
            return False

    async def _handle_card_click(
        self, interaction: discord.Interaction, card_index: int
    ) -> None:
        if self._board_message is None and interaction.message is not None:
            self._board_message = interaction.message
        # 3秒タイムアウト防止のためロック取得前に先行 defer する
        if not await self._safe_defer(interaction):
            return

        action_kind = "noop"
        action_embed: discord.Embed | None = None
        ephemeral_notice: str | None = None
        render_seq = 0
        expected_epoch = 0

        async with self.game.lock:
            if self.game.is_finished or self.game.is_aborted or self.game.is_busy:
                return
            limit_sec = (
                self.game.difficulty.time_limit_sec
                if self.game.difficulty.time_limit_sec is not None
                else self.game.difficulty.timeout_seconds
            )
            if (
                self.game.has_time_limit
                and time.monotonic() - self.game.started_at >= limit_sec
            ):
                self.game.is_aborted = True
                self.game.is_busy = False
                self._rebuild_buttons()
                self._render_seq += 1
                render_seq = self._render_seq
                action_embed = self.build_embed(
                    "**時間制限でゲームが終わっちゃっ...たぁ！**\n「みんな、時間制限なんかやめよう！馬鹿らしいよ！」\n「おい！みんな見てみろよ！ラブアンドピース！（パッチギ）」\n-# 「アーイク、アァ、アァ、アァ…」\n## 「終わり！閉廷！以上！皆解散！」"
                )
                self.stop()
                action_kind = "edit"
            elif interaction.user.id != self.game.current_player_id:
                ephemeral_notice = f"今は <@{self.game.current_player_id}> の手番だゾ。"
                action_kind = "ephemeral"
            else:
                card = self.game.cards[card_index]
                if card.is_center or card.matched_by is not None:
                    return
                if self.game.first_pick is None:
                    self.game.first_pick = card_index
                    if self.game.is_multiplayer and len(self.game.players) > 1:
                        self._restart_turn_timer()
                    self._rebuild_buttons()
                    self._render_seq += 1
                    render_seq = self._render_seq
                    action_embed = self.build_embed(
                        "1枚目をめくったゾ。2枚目を選んでくれよな～頼むよ～"
                    )
                    action_kind = "edit"
                elif card_index == self.game.first_pick:
                    return
                else:
                    # 2枚目
                    self._consecutive_timeouts.pop(interaction.user.id, None)
                    self.game.second_pick = card_index
                    self.game.moves += 1
                    first_card = self.game.cards[self.game.first_pick]
                    second_card = card

                    if (
                        first_card.emoji is not None
                        and second_card.emoji is not None
                        and first_card.emoji.id == second_card.emoji.id
                    ):
                        # 一致！
                        first_card.matched_by = interaction.user.id
                        second_card.matched_by = interaction.user.id
                        self.game.scores[interaction.user.id] = (
                            self.game.scores.get(interaction.user.id, 0) + 1
                        )
                        self.game.first_pick = None
                        self.game.second_pick = None
                        self._rebuild_buttons()
                        self._render_seq += 1
                        render_seq = self._render_seq
                        if self.game.is_finished:
                            self.stop()
                            elapsed = time.monotonic() - self.game.started_at
                            forced = getattr(
                                interaction.client, "debug_next_shinkei_result", None
                            )
                            if forced is not None:
                                interaction.client.debug_next_shinkei_result = None  # type: ignore[attr-defined]
                                apply_forced_shinkei_moves(self.game, forced)
                            storage = getattr(interaction.client, "storage", None)
                            reward_note = (
                                _apply_shinkei_clear_rewards(storage, self.game, elapsed)
                                if isinstance(storage, ProxyStorage)
                                else None
                            )
                            action_embed = self.build_embed(reward_note=reward_note)
                        else:
                            forced_interval = self.game.difficulty.forced_shuffle_interval
                            shuffled = False
                            if (
                                forced_interval > 0
                                and self.game.moves > 0
                                and self.game.moves % forced_interval == 0
                            ):
                                shuffled = self.game.shuffle_unmatched()
                            note = f"✨ <@{interaction.user.id}> が {first_card.emoji} を揃えたゾ！"
                            if self.game.is_multiplayer:
                                note += " 連続手番！"
                            if shuffled:
                                note = (
                                    f"🌪️ **{forced_interval}ターン経過！強制シャッフル発動！！（絶望）**\n"
                                    + note
                                )
                            if self.game.is_multiplayer and len(self.game.players) > 1:
                                self._restart_turn_timer()
                            action_embed = self.build_embed(note)
                        action_kind = "edit"
                    else:
                        # 不一致：一定時間見せてから裏に戻す
                        self.game.is_busy = True
                        expected_epoch = self.game.turn_epoch
                        self._rebuild_buttons()
                        self._render_seq += 1
                        render_seq = self._render_seq
                        action_embed = self.build_embed(
                            "❌ ハズレ！まもなく裏に戻るゾ。みとけよみとけよ～"
                        )
                        action_kind = "mismatch"

        if action_kind == "noop":
            return
        if action_kind == "ephemeral" and ephemeral_notice is not None:
            if interaction.response.is_done():
                await safe_discord_call(
                    lambda: interaction.followup.send(
                        ephemeral_notice, ephemeral=True
                    ),
                    context="shinkei.wrong_turn_followup",
                )
            return

        if action_kind != "mismatch":
            if action_embed is not None:
                await self._sync_board_message(
                    interaction, action_embed, target_seq=render_seq
                )
            return

        busy_cleared = False
        try:
            if action_embed is not None:
                synced = await self._sync_board_message(
                    interaction, action_embed, target_seq=render_seq, schedule_retry=False
                )
                if not synced:
                    # 公開表示に失敗した場合は即座にリセットして次の操作を受け付ける
                    resync_embed: discord.Embed | None = None
                    resync_seq = 0
                    async with self.game.lock:
                        if (
                            self.game.turn_epoch == expected_epoch
                            and not self.game.is_aborted
                            and not self.game.is_finished
                            and self.game.is_busy
                        ):
                            self.game.first_pick = None
                            self.game.second_pick = None
                            self.game.is_busy = False
                            self.game.maybe_apply_turn_shuffle()
                            if self.game.is_multiplayer:
                                self.game.advance_turn()
                                if len(self.game.players) > 1:
                                    self._restart_turn_timer()
                            self._render_seq += 1
                            resync_seq = self._render_seq
                            self._rebuild_buttons()
                            resync_embed = self.build_embed(
                                "盤面を復旧したゾ。次のカードを選んでくれよな～"
                            )
                        busy_cleared = True
                    if resync_embed is not None:
                        await self._sync_board_message(
                            interaction, resync_embed, target_seq=resync_seq
                        )
                    return

            await asyncio.sleep(self.game.difficulty.reveal_seconds)

            next_embed: discord.Embed | None = None
            next_seq = 0
            async with self.game.lock:
                busy_cleared = True
                if self.game.turn_epoch != expected_epoch or not self.game.is_busy:
                    return
                self.game.first_pick = None
                self.game.second_pick = None
                self.game.is_busy = False
                if self.game.is_aborted or self.game.is_finished:
                    self._rebuild_buttons()
                    return
                shuffled = False
                forced_interval = self.game.difficulty.forced_shuffle_interval
                is_forced_shuffle = (
                    forced_interval > 0
                    and self.game.moves > 0
                    and self.game.moves % forced_interval == 0
                )
                if is_forced_shuffle or (
                    self.game.difficulty.shuffle_chance > 0.0
                    and random.random() < self.game.difficulty.shuffle_chance
                ):
                    shuffled = self.game.shuffle_unmatched()

                if self.game.is_multiplayer and self.game.turn_epoch == expected_epoch:
                    self.game.advance_turn()
                    if len(self.game.players) > 1:
                        self._restart_turn_timer()
                self._rebuild_buttons()
                self._render_seq += 1
                next_seq = self._render_seq
                note = (
                    f"次は <@{self.game.current_player_id}> の手番です！"
                    if self.game.is_multiplayer
                    else "次のカードを選んでくれよ〜（マジキチスマイル）"
                )
                if shuffled:
                    if is_forced_shuffle:
                        note = (
                            f"🌪️ **{forced_interval}ターン経過！強制シャッフル発動！！（絶望）**\n"
                            + note
                        )
                    else:
                        note = (
                            "🌪️ **イキスギミック発動！残りのカードがシャッフルされたゾ！！（絶望）**\n"
                            + note
                        )
                next_embed = self.build_embed(note)

            if next_embed is not None:
                await self._sync_board_message(
                    interaction, next_embed, target_seq=next_seq
                )
        finally:
            if not busy_cleared:
                async def _recover_busy_state() -> None:
                    recover_embed: discord.Embed | None = None
                    recover_seq = 0
                    async with self.game.lock:
                        if self.game.is_busy and self.game.turn_epoch == expected_epoch:
                            self.game.first_pick = None
                            self.game.second_pick = None
                            self.game.is_busy = False
                            if not self.game.is_aborted and not self.game.is_finished:
                                self.game.maybe_apply_turn_shuffle()
                            if (
                                not self.game.is_aborted
                                and not self.game.is_finished
                                and self.game.is_multiplayer
                            ):
                                self.game.advance_turn()
                                if len(self.game.players) > 1:
                                    self._restart_turn_timer()
                            self._rebuild_buttons()
                            self._render_seq += 1
                            recover_seq = self._render_seq
                            if not self.game.is_aborted and not self.game.is_finished:
                                recover_embed = self.build_embed(
                                    "盤面を復旧したゾ。次のカードを選んでくれよな～"
                                )
                    if recover_embed is not None and self._board_message is not None:
                        await self._sync_board_message(
                            interaction, recover_embed, target_seq=recover_seq
                        )

                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(_recover_busy_state())
                except RuntimeError:
                    pass


class ShinkeiQuitConfirmView(discord.ui.View):
    """途中閉廷・離脱の確認 View。"""

    def __init__(
        self, board_view: ShinkeiBoardView, board_message: discord.Message | None
    ) -> None:
        super().__init__(timeout=60)
        self.board_view = board_view
        self.board_message = board_message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        storage = getattr(interaction.client, "storage", None)
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="閉廷/離脱", style=discord.ButtonStyle.danger)
    async def confirm_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.stop()
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        game = self.board_view.game
        board_embed: discord.Embed | None = None
        render_seq = 0
        early_msg: str | None = None
        outcome = "not_in_game"
        async with game.lock:
            if game.is_finished or game.is_aborted:
                early_msg = "ゲームはすでに閉廷してるゾ"
            else:
                prev_epoch = game.turn_epoch
                outcome = game.forfeit_player(interaction.user.id)
                if outcome == "not_in_game":
                    early_msg = "このゲームに参加してないゾ"
                else:
                    if game.turn_epoch != prev_epoch and game.is_busy:
                        game.is_busy = False
                        game.first_pick = None
                        game.second_pick = None
                    self.board_view._consecutive_timeouts.pop(interaction.user.id, None)
                    if outcome == "aborted":
                        self.board_view.stop()
                    elif len(game.players) == 1:
                        self.board_view._cancel_turn_timer()
                        self.board_view.ensure_deadline_timer()
                    elif game.turn_epoch != prev_epoch and game.is_multiplayer:
                        self.board_view._restart_turn_timer()
                    self.board_view._rebuild_buttons()
                    self.board_view._render_seq += 1
                    render_seq = self.board_view._render_seq
                    board_embed = self.board_view.build_embed()
        if early_msg is not None:
            try:
                await asyncio.wait_for(
                    interaction.edit_original_response(content=early_msg, view=None),
                    timeout=15.0,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            return

        target_message = self.board_message or self.board_view._board_message
        if target_message is not None and board_embed is not None:
            if self.board_view._board_message is None:
                self.board_view._board_message = target_message
            await self.board_view._sync_board_message(
                None,
                board_embed,
                target_seq=render_seq,
                schedule_retry=True,
                view_override=(None if outcome == "aborted" else self.board_view),
            )

        msg = (
            "ゲームを途中閉廷したゾ"
            if outcome == "aborted"
            else "ゲームから離脱したゾ。この戦いは負けた判定になったゾ"
        )
        await safe_discord_call(
            lambda: interaction.edit_original_response(content=msg, view=None),
            context="shinkei.quit_confirm_edit",
        )


MAX_MULTIPLAYER_PLAYERS = 4


class ShinkeiLobbyLeaveConfirmView(discord.ui.View):
    """マルチプレイ待機ロビーからの退出・途中閉廷確認 View。"""

    def __init__(
        self, lobby_view: ShinkeiLobbyView, lobby_message: discord.Message | None
    ) -> None:
        super().__init__(timeout=60)
        self.lobby_view = lobby_view
        self.lobby_message = lobby_message

    @discord.ui.button(label="はい（実行する）", style=discord.ButtonStyle.danger)
    async def confirm_leave(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user,
            getattr(interaction.client, "storage", None),
            interaction.guild_id,
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        self.stop()
        lv = self.lobby_view
        lobby_edit_embed: discord.Embed | None = None
        lobby_edit_view: discord.ui.View | None = None
        target_seq = 0
        is_close_edit = False
        reply_msg = ""
        async with lv.lock:
            if lv.is_closed:
                reply_msg = "このロビーはすでに閉廷・開始されているゾ。"
            elif interaction.user.id not in lv.players:
                reply_msg = "すでにロビーから退出しているゾ。"
            elif interaction.user.id == lv.host_id:
                lv.is_closed = True
                lv.stop()
                lv._render_seq += 1
                target_seq = lv._render_seq
                is_close_edit = True
                lobby_edit_embed = discord.Embed(
                    title=f"🃏 神経衰弱 募集閉廷（{lv.difficulty.label}）",
                    description="ホストによりロビーが途中閉廷されたゾ",
                    color=discord.Color.dark_grey(),
                )
                lobby_edit_view = None
                reply_msg = "ロビーを途中閉廷したゾ。"
            else:
                lv.players.remove(interaction.user.id)
                if len(lv.players) < MAX_MULTIPLAYER_PLAYERS:
                    lv.join_button.disabled = False
                lv._render_seq += 1
                target_seq = lv._render_seq
                lobby_edit_embed = lv.build_embed()
                lobby_edit_view = lv
                reply_msg = "ロビーから退出したゾ。"

        if lobby_edit_embed is not None and self.lobby_message is not None:
            async with lv._edit_lock:
                if target_seq == lv._render_seq and (is_close_edit or not lv.is_closed):
                    try:
                        await asyncio.wait_for(
                            self.lobby_message.edit(embed=lobby_edit_embed, view=lobby_edit_view),
                            timeout=15.0,
                        )
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
        try:
            await asyncio.wait_for(
                interaction.edit_original_response(content=reply_msg, view=None),
                timeout=15.0,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            pass

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel_leave(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user,
            getattr(interaction.client, "storage", None),
            interaction.guild_id,
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        self.stop()
        await safe_discord_call(
            lambda: interaction.response.edit_message(
                content="キャンセルしたゾ。", view=None
            ),
            context="shinkei.lobby_cancel_leave",
        )


class ShinkeiLobbyView(discord.ui.View):
    """マルチプレイ参加募集ロビー View。"""

    def __init__(
        self,
        host_id: int,
        difficulty: DifficultySpec,
        bot: YajuBot | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.host_id = host_id
        self.difficulty = difficulty
        self.bot = bot
        self.players: list[int] = [host_id]
        self.lock = asyncio.Lock()
        self._edit_lock = asyncio.Lock()
        self._render_seq: int = 0
        self.is_closed: bool = False
        self._lobby_message: discord.Message | None = None
        _ACTIVE_SHINKEI_AUX_VIEWS.add(self)

    def stop(self) -> None:
        _ACTIVE_SHINKEI_AUX_VIEWS.discard(self)
        super().stop()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        storage = getattr(self.bot or interaction.client, "storage", None)
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        async with self.lock:
            if self.is_closed:
                return
            self.is_closed = True
            self._render_seq += 1
            target_seq = self._render_seq
            self.stop()
            lobby_msg = self._lobby_message
        if lobby_msg is not None:
            embed = discord.Embed(
                title=f"🃏 神経衰弱 募集終了（{self.difficulty.label}）",
                description="募集時間切れのためロビーを終了したゾ。",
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

    def build_embed(self) -> discord.Embed:
        member_list = "\n".join(f"• <@{uid}>" for uid in self.players)
        embed = discord.Embed(
            title=f"🃏 神経衰弱（マルチプレイ募集 / {self.difficulty.label}）",
            description="参加したいホモは「参加する」ボタンを押そう（提案）\nホストが「ゲーム開始」を押すと始まるゾ",
            color=discord.Color.green(),
        )
        embed.add_field(
            name=f"参加メンバー（{len(self.players)} / {MAX_MULTIPLAYER_PLAYERS}人）",
            value=member_list,
            inline=False,
        )
        return embed

    @discord.ui.button(label="参加する", emoji="✋", style=discord.ButtonStyle.primary)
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
                early_error = ("このロビーはすでに閉廷・開始されているゾ。", "shinkei.lobby_closed")
            elif interaction.user.id in self.players:
                early_error = ("すでに参加してるゾ。", "shinkei.lobby_already")
            elif len(self.players) >= MAX_MULTIPLAYER_PLAYERS:
                early_error = (f"最大 {MAX_MULTIPLAYER_PLAYERS} 人までしか参加できないゾ。", "shinkei.lobby_full")
            else:
                self.players.append(interaction.user.id)
                if len(self.players) >= MAX_MULTIPLAYER_PLAYERS:
                    button.disabled = True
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

        join_failed_msg: str | None = None
        rollback_embed: discord.Embed | None = None
        rollback_seq = 0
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
                        self.stop()
                        join_failed_msg = "ロビーメッセージが削除されていたため募集を終了したゾ。"
                    else:
                        if interaction.user.id in self.players:
                            self.players.remove(interaction.user.id)
                        button.disabled = len(self.players) >= MAX_MULTIPLAYER_PLAYERS
                        self._render_seq += 1
                        rollback_seq = self._render_seq
                        rollback_embed = self.build_embed()
                        join_failed_msg = "通信エラーにより参加できなかったゾ。もう一度試してくれよな～"
        except (discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            async with self.lock:
                if not self.is_closed:
                    if interaction.user.id in self.players:
                        self.players.remove(interaction.user.id)
                    button.disabled = len(self.players) >= MAX_MULTIPLAYER_PLAYERS
                    self._render_seq += 1
                    rollback_seq = self._render_seq
                    rollback_embed = self.build_embed()
                    join_failed_msg = "通信エラーにより参加できなかったゾ。もう一度試してくれよな～"
        if rollback_embed is not None and self._lobby_message is not None:
            async with self._edit_lock:
                if not self.is_closed and rollback_seq == self._render_seq:
                    await safe_discord_call(
                        lambda: self._lobby_message.edit(embed=rollback_embed, view=self),  # type: ignore[union-attr]
                        context="shinkei.join_rollback_resync",
                    )
        if join_failed_msg is not None:
            await safe_discord_call(
                lambda: interaction.followup.send(join_failed_msg, ephemeral=True),
                context="shinkei.join_fail_notify",
            )

    @discord.ui.button(label="ゲーム開始", emoji="▶️", style=discord.ButtonStyle.success)
    async def start_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        early_error: tuple[str, str] | None = None
        board: ShinkeiBoardView | None = None
        lobby_msg: discord.Message | None = None
        async with self.lock:
            self._lobby_message = interaction.message
            lobby_msg = self._lobby_message
            if self.is_closed:
                early_error = ("このロビーはすでに閉廷・開始されているゾ。", "shinkei.start_closed")
            elif interaction.user.id != self.host_id:
                early_error = ("ゲーム開始はホストのみ押せるゾ。", "shinkei.start_not_host")
            elif interaction.guild is None:
                return
            else:
                try:
                    game = create_shinkei_game(interaction.guild, self.difficulty, self.players)
                except ValueError as exc:
                    early_error = (str(exc), "shinkei.start_err")
                else:
                    self.is_closed = True
                    self._render_seq += 1
                    self.stop()
                    board = ShinkeiBoardView(
                        game,
                        board_message=interaction.message,
                        bot=interaction.client if isinstance(interaction.client, YajuBot) else None,
                    )
        if early_error is not None:
            err_msg, err_ctx = early_error
            await safe_discord_call(
                lambda: interaction.followup.send(err_msg, ephemeral=True),
                context=err_ctx,
            )
            return
        assert board is not None
        start_failed_msg: str | None = None
        try:
            async with board.game.lock:
                if board.game.is_aborted or board.is_finished():
                    return
                board._render_seq += 1
                init_seq = board._render_seq
                init_embed = board.build_embed()
            async with self._edit_lock:
                async with board._edit_lock:
                    if board.game.is_aborted or init_seq != board._render_seq:
                        return
                    await asyncio.wait_for(
                        interaction.edit_original_response(
                            content=None, embed=init_embed, view=board
                        ),
                        timeout=15.0,
                    )
                    board._last_synced_seq = max(board._last_synced_seq, init_seq)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError) as exc:
            async with board.game.lock:
                board.game.is_aborted = True
                board._render_seq += 1
                abort_seq = board._render_seq
                board.stop()
            if isinstance(exc, discord.NotFound) and getattr(exc, "code", None) == 10008:
                start_failed_msg = "ロビーメッセージが削除されていたためゲームを開始できなかったゾ。"
            else:
                start_failed_msg = "通信エラーによりゲームを開始できなかったゾ。もう一度 `/shinkei` から募集してくれよな～"
                if lobby_msg is not None:
                    abort_embed = discord.Embed(
                        title="🃏 神経衰弱 開始中止",
                        description="通信エラーによりゲーム開始を完了できなかったため閉廷したゾ。",
                        color=discord.Color.dark_grey(),
                    )
                    async with self._edit_lock:
                        async with board._edit_lock:
                            if abort_seq == board._render_seq:
                                await safe_discord_call(
                                    lambda: lobby_msg.edit(embed=abort_embed, view=None),
                                    context="shinkei.start_abort_edit",
                                )
        except BaseException:
            board.game.is_aborted = True
            board.stop()
            raise
        if start_failed_msg is not None:
            await safe_discord_call(
                lambda: interaction.followup.send(start_failed_msg, ephemeral=True),
                context="shinkei.start_fail_notify",
            )

    @discord.ui.button(label="退出 / 閉廷", emoji="🚪", style=discord.ButtonStyle.danger)
    async def leave_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        early_error: tuple[str, str] | None = None
        confirm_msg: str | None = None
        confirm_view: ShinkeiLobbyLeaveConfirmView | None = None
        async with self.lock:
            self._lobby_message = interaction.message
            if self.is_closed:
                early_error = ("このロビーはすでに閉廷・開始されているゾ。", "shinkei.leave_closed")
            elif interaction.user.id not in self.players:
                early_error = ("このロビーに参加していないゾ。", "shinkei.leave_not_member")
            else:
                confirm_msg = (
                    "ホストが抜けるとロビーが途中閉廷になるゾ。"
                    if interaction.user.id == self.host_id
                    else "ロビーから退出するゾ？"
                )
                confirm_view = ShinkeiLobbyLeaveConfirmView(self, interaction.message)
        if early_error is not None:
            err_text, err_ctx = early_error
            await safe_discord_call(
                lambda: interaction.followup.send(err_text, ephemeral=True),
                context=err_ctx,
            )
            return
        assert confirm_msg is not None and confirm_view is not None
        sent = await safe_discord_call(
            lambda: interaction.followup.send(confirm_msg, view=confirm_view, ephemeral=True),
            context="shinkei.leave_confirm",
        )
        if sent is None:
            confirm_view.stop()


class ShinkeiModeSelectView(discord.ui.View):
    """1人プレイ / マルチプレイ選択 View。"""

    def __init__(
        self, host_id: int, difficulty: DifficultySpec, bot: YajuBot | None = None
    ) -> None:
        super().__init__(timeout=120)
        self.host_id = host_id
        self.difficulty = difficulty
        self.bot = bot
        self._chosen = False
        _ACTIVE_SHINKEI_AUX_VIEWS.add(self)

    def stop(self) -> None:
        _ACTIVE_SHINKEI_AUX_VIEWS.discard(self)
        super().stop()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        storage = getattr(self.bot or interaction.client, "storage", None)
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="1人プレイ", emoji="👤", style=discord.ButtonStyle.primary)
    async def solo_button(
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
        if interaction.guild is None:
            return
        try:
            game = create_shinkei_game(
                interaction.guild, self.difficulty, [self.host_id]
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        self._chosen = True
        board = ShinkeiBoardView(
            game,
            board_message=interaction.message,
            bot=interaction.client if isinstance(interaction.client, YajuBot) else None,
        )
        self.stop()
        try:
            await interaction.response.edit_message(
                content=None, embed=board.build_embed(), view=board
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            board.stop()

    @discord.ui.button(
        label="マルチプレイ（募集）", emoji="👥", style=discord.ButtonStyle.success
    )
    async def multi_button(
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
        lobby = ShinkeiLobbyView(
            self.host_id,
            self.difficulty,
            bot=interaction.client if isinstance(interaction.client, YajuBot) else None,
        )
        lobby._lobby_message = interaction.message
        self.stop()
        try:
            await interaction.response.edit_message(
                content=None, embed=lobby.build_embed(), view=lobby
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            lobby.is_closed = True
            lobby.stop()

    @discord.ui.button(
        label="戻る", emoji="↩️", style=discord.ButtonStyle.secondary
    )
    async def back_button(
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
        unlocked = False
        if interaction.guild is not None and hasattr(interaction.client, "storage"):
            unlocked = interaction.client.storage.has_cleared_shinkei(
                interaction.guild.id, "ikisugi", self.host_id
            )
        view = ShinkeiDifficultySelectView(
            self.host_id, unlocked_super_ikisugi=unlocked, bot=self.bot
        )
        try:
            await interaction.response.edit_message(
                content="🃏 **神経衰弱**\n難易度を選択してください、なんでもしますから（なんでもするとは言ってない）",
                view=view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            view.stop()


IKISUGI_GIMMICK_NOTE = (
    "\n\n **イキスギミックを説明して差し上げろ**\n"
    "・まずうちさぁ…外した時の猶予時間、**0.8秒**しかないんだけど…（脳みそ）焼いてかない？\n"
    "・外すと **約19%の確率** で残りのカードが勝手に **シャッフル** されるゾ。何度もリピートして見てくれ（絶望）\n"
    "・おっ、大丈夫か大丈夫か？諦めたい時は真ん中の「🏳️」から逃げよう。 馬鹿野郎お前俺は勝つぞお前！\n"
    "・※クリアするとさらにキツい難易度が解放されるゾ。みたけりゃ見せてやるよ（震え声）"
)
SUPER_IKISUGI_GIMMICK_NOTE = (
    "\n\n **超・ネクタイイキスギミック**\n"
    "・外した時の猶予時間はわずか **0.5秒**。（すぐシャッフルされる札なんて）見る必要なんかあるんですか（正論）\n"
    "・外すと **20%の確率** で残りのカードが **シャッフル** されるゾ。チョーSだよな！\n"
    "・さらに **7ターンごと** に残りのカードが **強制シャッフル** されるゾ！ こっちの事情も考えてよ（棒読み）\n"
    "・制限時間は **4分** だゾ。タイムどう？伸びた？伸びない？"
)


class ShinkeiDifficultySelectView(discord.ui.View):
    """難易度選択 View。"""

    def __init__(
        self,
        host_id: int,
        *,
        unlocked_super_ikisugi: bool = False,
        bot: YajuBot | None = None,
    ) -> None:
        super().__init__(timeout=120)
        self.host_id = host_id
        self.bot = bot
        self._chosen = False
        _ACTIVE_SHINKEI_AUX_VIEWS.add(self)
        if not unlocked_super_ikisugi:
            self.remove_item(self.super_ikisugi_btn)

    def stop(self) -> None:
        _ACTIVE_SHINKEI_AUX_VIEWS.discard(self)
        super().stop()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        storage = getattr(self.bot or interaction.client, "storage", None)
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return False
        return True

    async def _choose(
        self, interaction: discord.Interaction, diff_key: str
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
        if interaction.guild is None:
            return
        diff = DIFFICULTIES[diff_key]
        usable_count = sum(1 for e in interaction.guild.emojis if e.available)
        if usable_count < diff.required_pairs:
            await interaction.response.send_message(
                f"サーバーのカスタム絵文字が {diff.required_pairs} 種類未満のため「{diff.label}」を開始できないゾ（現在 {usable_count} 種類）。",
                ephemeral=True,
            )
            return
        self._chosen = True
        self.stop()
        mode_view = ShinkeiModeSelectView(
            self.host_id,
            diff,
            bot=interaction.client if isinstance(interaction.client, YajuBot) else None,
        )
        if diff.key == "ikisugi":
            note = IKISUGI_GIMMICK_NOTE
        elif diff.key == "super_ikisugi":
            note = SUPER_IKISUGI_GIMMICK_NOTE
        else:
            note = ""
        try:
            await interaction.response.edit_message(
                content=f"🃏 **神経衰弱（{diff.rows}×{diff.cols} / {diff.label}）**\nプレイモードを選択して、六尺、サポーターになって、H、しよう（提案）{note}",
                view=mode_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            mode_view.stop()

    @discord.ui.button(label="かんたん (3×4)", style=discord.ButtonStyle.success, row=0)
    async def easy_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._choose(interaction, "easy")

    @discord.ui.button(label="ふつう (4×4)", style=discord.ButtonStyle.primary, row=0)
    async def normal_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._choose(interaction, "normal")

    @discord.ui.button(label="むずかしい (5×5)", style=discord.ButtonStyle.secondary, row=1)
    async def hard_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._choose(interaction, "hard")

    @discord.ui.button(
        label="ｲｷｽｷﾞｨ!ｲｸｩｲｸｲｸ...ｱｯﾊｯ､ﾝｱｯｰ!!! (5×5、ｲｷｽｷﾞﾐｯｸ付き)",
        style=discord.ButtonStyle.danger,
        row=1,
    )
    async def ikisugi_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._choose(interaction, "ikisugi")

    @discord.ui.button(
        label="超・ネクタイイキスギ (5×5、超鬼畜ギミック)",
        style=discord.ButtonStyle.danger,
        row=2,
    )
    async def super_ikisugi_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._choose(interaction, "super_ikisugi")


class ShinkeiCog(commands.Cog):
    """神経衰弱コマンドを提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot

    async def cog_unload(self) -> None:
        for aux_view in list(_ACTIVE_SHINKEI_AUX_VIEWS):
            aux_bot = getattr(aux_view, "bot", None)
            if aux_bot is None or aux_bot is self.bot:
                if hasattr(aux_view, "is_closed"):
                    setattr(aux_view, "is_closed", True)
                aux_view.stop()
        for board in list(_ACTIVE_SHINKEI_BOARDS):
            if board._bot is None or board._bot is self.bot:
                board.game.is_aborted = True
                board.game.is_busy = False
                board._cancel_resync_task()
                board.stop()

    @app_commands.command(
        name="shinkei",
        description="鯖の絵文字で視認性がカスすぎる神経衰弱をしよう（提案）",
    )
    @app_commands.guild_only()
    async def shinkei_cmd(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるからね。そして天は泣き、大地は震えるだろうね。", ephemeral=True
            )
            return

        unlocked = self.bot.storage.has_cleared_shinkei(
            guild.id, "ikisugi", interaction.user.id
        )
        view = ShinkeiDifficultySelectView(
            interaction.user.id, unlocked_super_ikisugi=unlocked, bot=self.bot
        )
        await interaction.response.send_message(
            "🃏 **神経衰弱**\n難易度を選択してください、なんでもしますから（なんでもするとは言ってない）",
            view=view,
        )


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(ShinkeiCog(bot))
