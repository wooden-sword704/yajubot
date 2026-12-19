"""タドコイン通貨システム・サーバー絵文字スロット・リーダーボードを提供する Cog。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import random
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from yajubot.bot import YajuBot
from yajubot.cogs.roles import (
    _fetch_fresh_bot_member,
    _fetch_fresh_member,
    _get_role_user_lock,
    grant_role_safely,
    inspect_self_role,
)
from yajubot.ratelimit import safe_discord_call
from yajubot.storage import is_user_allowed_in_guild
from yajubot.storage import JST

logger = logging.getLogger(__name__)
_SLOT_SYMBOLS_CACHE: dict[tuple[int, str, tuple[str, ...]], list[str]] = {}
_get_sub_role_lock = _get_role_user_lock
_ACTIVE_TATSU_MIGRATION_TASKS: set[asyncio.Task[object]] = set()

CHAT_REWARD_AMOUNT = 2
CHAT_REWARD_COOLDOWN_SECONDS = 15.0
SLOT_COOLDOWN_SECONDS = 10.0
SLOT_MIN_BET = 500
SUB_ROLE_BILLING_SECONDS = 7 * 24 * 60 * 60
TATSU_API_BASE = "https://api.tatsu.gg/v1"
TATSU_MIGRATE_MULTIPLIER = 15
TATSU_MAX_DEDUCT_PER_REQUEST = 100_000

_TATSU_MIGRATE_LOCKS: weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
_SUB_BILLING_RUN_LOCKS: weakref.WeakKeyDictionary[object, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_sub_billing_run_lock(bot: object) -> asyncio.Lock:
    lock = _SUB_BILLING_RUN_LOCKS.get(bot)
    if lock is None:
        lock = asyncio.Lock()
        _SUB_BILLING_RUN_LOCKS[bot] = lock
    return lock


def _get_tatsu_migrate_lock(guild_id: int, user_id: int) -> asyncio.Lock:
    key = (guild_id, user_id)
    lock = _TATSU_MIGRATE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _TATSU_MIGRATE_LOCKS[key] = lock
    return lock


class TatsuApiError(Exception):
    """Tatsu API 呼び出し時のエラー。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        is_transport_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.is_transport_error = is_transport_error


async def fetch_tatsu_guild_points(
    api_key: str,
    guild_id: int,
    user_id: int,
    *,
    session: aiohttp.ClientSession | None = None,
) -> int:
    """Tatsu API v1 から指定サーバー・ユーザーのサーバーポイントを取得する。"""
    url = f"{TATSU_API_BASE}/guilds/{guild_id}/members/{user_id}/points"
    headers = {"Authorization": api_key}
    timeout = aiohttp.ClientTimeout(total=10)
    own_session = session is None
    client = session or aiohttp.ClientSession(timeout=timeout)
    try:
        async with client.get(url, headers=headers) as resp:
            if resp.status == 404:
                return 0
            if resp.status == 429:
                raise TatsuApiError(
                    "Tatsu API が混雑しているゾ（レート制限）。少し待ってからやり直してくれよな～",
                    status_code=429,
                )
            if resp.status in (401, 403):
                logger.warning(
                    "Tatsu API 認証/権限エラー (status=%d, guild=%d)",
                    resp.status,
                    guild_id,
                )
                raise TatsuApiError(
                    "Tatsu API キーまたはサーバー権限の設定に問題があるゾ。管理者に連絡してくれよな～",
                    status_code=resp.status,
                )
            if resp.status != 200:
                logger.warning(
                    "Tatsu API 取得エラー (status=%d, guild=%d, user=%d)",
                    resp.status,
                    guild_id,
                    user_id,
                )
                raise TatsuApiError(
                    "Tatsu API からのポイント取得に失敗したゾ。時間をおいて再度試してくれよな～",
                    status_code=resp.status,
                )
            data = await resp.json(content_type=None)
    except TatsuApiError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        logger.warning("Tatsu API 通信エラー (GET points): %s", exc)
        raise TatsuApiError(
            "Tatsu API との通信に失敗したゾ。時間をおいて再度試してくれよな～"
        ) from exc
    finally:
        if own_session:
            await client.close()

    if not isinstance(data, dict):
        raise TatsuApiError("Tatsu API の応答形式が不正だゾ。")
    raw_points = data.get("points", 0)
    if (
        isinstance(raw_points, bool)
        or not isinstance(raw_points, (int, float))
        or not math.isfinite(raw_points)
    ):
        raise TatsuApiError("Tatsu API のポイント値が不正だゾ。")
    return max(0, int(raw_points))


async def deduct_tatsu_guild_points(
    api_key: str,
    guild_id: int,
    user_id: int,
    amount: int,
    *,
    session: aiohttp.ClientSession | None = None,
) -> int:
    """Tatsu API v1 で指定サーバー・ユーザーのサーバーポイントを減算する（action=1）。"""
    if amount <= 0:
        return 0
    url = f"{TATSU_API_BASE}/guilds/{guild_id}/members/{user_id}/points"
    headers = {
        "Authorization": api_key,
        "Content-Type": "application/json",
    }
    payload = {"action": 1, "amount": int(amount)}
    timeout = aiohttp.ClientTimeout(total=10)
    own_session = session is None
    client = session or aiohttp.ClientSession(timeout=timeout)
    try:
        async with client.patch(url, headers=headers, json=payload) as resp:
            if resp.status == 429:
                raise TatsuApiError(
                    "Tatsu API が混雑しているゾ（レート制限）。少し待ってからやり直してくれよな～",
                    status_code=429,
                )
            if resp.status in (401, 403):
                logger.warning(
                    "Tatsu API 減算権限エラー (status=%d, guild=%d)",
                    resp.status,
                    guild_id,
                )
                raise TatsuApiError(
                    "Tatsu 側のポイント減算権限がないため移行を中止したゾ。管理者に連絡してくれよな～",
                    status_code=resp.status,
                )
            if resp.status != 200:
                logger.warning(
                    "Tatsu API 減算エラー (status=%d, guild=%d, user=%d)",
                    resp.status,
                    guild_id,
                    user_id,
                )
                raise TatsuApiError(
                    "Tatsu 側のポイント減算に失敗したため移行を中止したゾ。時間をおいて再度試してくれよな～",
                    status_code=resp.status,
                    is_transport_error=(resp.status >= 500),
                )
            data = await resp.json(content_type=None)
    except TatsuApiError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        logger.warning("Tatsu API 通信エラー (PATCH points): %s", exc)
        raise TatsuApiError(
            "Tatsu API との通信に失敗したため移行を中止したゾ。時間をおいて再度試してくれよな～",
            is_transport_error=True,
        ) from exc
    finally:
        if own_session:
            await client.close()

    if (
        isinstance(data, dict)
        and not isinstance(data.get("points"), bool)
        and isinstance(data.get("points"), (int, float))
        and math.isfinite(data["points"])
    ):
        return max(0, int(data["points"]))
    raise TatsuApiError(
        "Tatsu API の減算応答形式が不正だゾ。",
        is_transport_error=True,
    )

FALLBACK_SLOT_EMOJIS: tuple[str, ...] = ("🍒", "🍋", "🍇", "🔔", "💎")
SLOT_SYMBOL_COUNT = 5

LEADERBOARD_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("tadocoin", "💰 タドコイン所持量"),
    ("bump_rta", "⚡ Bump RTA 最速タイム"),
    ("shinkei_easy", "🃏 神経衰弱 最速クリア（かんたん）"),
    ("shinkei_normal", "🃏 神経衰弱 最速クリア（ふつう）"),
    ("shinkei_hard", "🃏 神経衰弱 最速クリア（むずかしい）"),
    ("shinkei_ikisugi", "🃏 神経衰弱 最速クリア（ｲｷｽｷﾞ）"),
    ("shinkei_super_ikisugi", "🃏 神経衰弱 最速クリア（超ｲｷｽｷﾞ）"),
)


@dataclass(frozen=True, slots=True)
class SlotOutcome:
    """スロットの抽選結果と配当。"""

    reels: tuple[str, str, str]
    payout: int
    tier_label: str
    multiplier_text: str
    is_jackpot: bool = False
    is_win: bool = False


def _daily_rng(guild_id: int, day_str: str) -> random.Random:
    seed_bytes = hashlib.sha256(f"{guild_id}:{day_str}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(seed_bytes, "big"))


def select_slot_symbols(
    guild: discord.Guild | None,
    *,
    day_key: str | None = None,
) -> list[str]:
    """サーバー絵文字から日替わり（JST日付・全ユーザー固定・2日連続防止）でスロット用シンボルを5種類選ぶ。"""
    if day_key is not None:
        target_date = date.fromisoformat(day_key)
    else:
        target_date = datetime.now(JST).date()
    guild_id = guild.id if guild is not None else 0

    usable_emojis = (
        sorted((e for e in guild.emojis if e.available), key=lambda e: e.id)
        if guild is not None
        else []
    )
    usable = [str(e) for e in usable_emojis]
    if len(usable) >= SLOT_SYMBOL_COUNT:
        pool = usable
    else:
        pool = list(usable)
        for fallback in FALLBACK_SLOT_EMOJIS:
            if fallback not in pool:
                pool.append(fallback)

    cache_key = (guild_id, target_date.strftime("%Y-%m-%d"), tuple(pool))
    cached = _SLOT_SYMBOLS_CACHE.get(cache_key)
    if cached is not None:
        return list(cached)

    # 年初10日前から順に特賞シンボルを決定し、2日以上連続で同じ特賞にならないようにする
    start_date = date(target_date.year, 1, 1) - timedelta(days=10)
    prev_special: str | None = None
    cur_date = start_date
    special = pool[0]
    while cur_date <= target_date:
        day_str = cur_date.strftime("%Y-%m-%d")
        rng = _daily_rng(guild_id, day_str)
        candidates = (
            [s for s in pool if s != prev_special] if len(pool) > 1 else pool
        )
        special = candidates[rng.randrange(len(candidates))]
        prev_special = special
        cur_date += timedelta(days=1)

    today_rng = _daily_rng(guild_id, target_date.strftime("%Y-%m-%d"))
    remaining_pool = [s for s in pool if s != special]
    others = today_rng.sample(
        remaining_pool, min(SLOT_SYMBOL_COUNT - 1, len(remaining_pool))
    )
    result = [special, *others]
    if len(_SLOT_SYMBOLS_CACHE) >= 256:
        _SLOT_SYMBOLS_CACHE.clear()
    _SLOT_SYMBOLS_CACHE[cache_key] = result
    return list(result)


# 期待値: 0.003*100 + 0.070*3 + 0.400*1.1 + 0.527*0 = 0.950 (RTP 95.0% / 当たり率 47.3%)
SLOT_OUTCOME_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("jackpot", 0.003),
    ("three_kind", 0.070),
    ("two_kind", 0.400),
    ("loss", 0.527),
)


def _draw_slot_reels(
    symbols: list[str], *, forced_outcome: str | None = None
) -> tuple[str, str, str]:
    """SLOT_OUTCOME_WEIGHTS の確率分布（または強制指定）に従って3リールの出目を抽選する。"""
    tiers = [t for t, _ in SLOT_OUTCOME_WEIGHTS]
    weights = [w for _, w in SLOT_OUTCOME_WEIGHTS]
    outcome_tier = (
        forced_outcome
        if forced_outcome in tiers
        else random.choices(tiers, weights=weights, k=1)[0]
    )

    if outcome_tier == "jackpot":
        sym = symbols[0]
        return (sym, sym, sym)
    if outcome_tier == "three_kind":
        pool = symbols[1:] if len(symbols) > 1 else symbols
        sym = random.choice(pool)
        return (sym, sym, sym)
    if outcome_tier == "two_kind" and len(symbols) >= 2:
        pair_sym, other_sym = random.sample(symbols, 2)
        reels = [pair_sym, pair_sym, other_sym]
        random.shuffle(reels)
        return (reels[0], reels[1], reels[2])
    if len(symbols) >= 3:
        picked = random.sample(symbols, 3)
        return (picked[0], picked[1], picked[2])
    return (symbols[0], symbols[0], symbols[0])


def evaluate_slot_spin(
    symbols: list[str],
    bet: int,
    *,
    reels: tuple[str, str, str] | None = None,
    forced_outcome: str | None = None,
) -> SlotOutcome:
    """3リールの出目を抽選・判定し、配当を返す。"""
    if reels is None:
        r1, r2, r3 = _draw_slot_reels(symbols, forced_outcome=forced_outcome)
    else:
        r1, r2, r3 = reels

    if r1 == r2 == r3:
        if symbols and r1 == symbols[0]:
            payout = bet * 100
            return SlotOutcome(
                reels=(r1, r2, r3),
                payout=payout,
                tier_label="**ｲ　ｷ　ｽ　ｷﾞ　ｼﾞ　ｬ　ｯ　ｸ　ﾎﾟ　ｯ　ﾄ**",
                multiplier_text="掛け金は100倍で帰ってくるゾ。俺ノンケちゃうかもしれんな（覚醒）",
                is_jackpot=True,
                is_win=True,
            )
        payout = bet * 3
        return SlotOutcome(
            reels=(r1, r2, r3),
            payout=payout,
            tier_label="**ヤジュヤジュ勝利**",
            multiplier_text="当たり。掛け金は3倍で帰ってくるゾ",
            is_win=True,
        )

    if r1 == r2 or r2 == r3 or r1 == r3:
        payout = max(bet+1, int(bet * 1.1))   # 1.1x
        return SlotOutcome(
            reels=(r1, r2, r3),
            payout=payout,
            tier_label="**気持ちいいですね（建前）気持ちよくはない！（本音）**",
            multiplier_text="小当たり。掛け金は1.1倍で帰ってくるゾ",
            is_win=True,
        )

    return SlotOutcome(
        reels=(r1, r2, r3),
        payout=0,
        tier_label="<a:AikyouTakuya:1574817132863168543> あーつまんね",
        multiplier_text="ハズレ、掛け金は消滅。TKGW様逃げてはダメですよ？",
    )


def _build_slot_frame(r1: str, r2: str, r3: str) -> str:
    return f"{r1}  │  {r2}  │  {r3}"


def build_slot_spin_embed(
    user: discord.abc.User,
    bet: int,
    r1: str,
    r2: str,
    r3: str,
    status_text: str,
    *,
    color: discord.Color | None = None,
) -> discord.Embed:
    """スロット回転中・停止途中の Embed を生成する。"""
    embed = discord.Embed(
        title="INMU CASINO",
        description=f"{_build_slot_frame(r1, r2, r3)}\n\n{status_text}",
        color=color or discord.Color.blurple(),
    )
    embed.add_field(name="賭け金", value=f"**{bet:,}** タドコイン", inline=True)
    embed.set_footer(text=f"挑戦者: {user.display_name}")
    return embed


def build_slot_result_embed(
    user: discord.abc.User,
    bet: int,
    outcome: SlotOutcome,
    new_balance: int,
    special_symbol: str,
) -> discord.Embed:
    """スロット最終結果の Embed を生成する。"""
    r1, r2, r3 = outcome.reels
    if outcome.is_jackpot:
        color = discord.Color.gold()
    elif outcome.is_win:
        color = discord.Color.green()
    else:
        color = discord.Color.dark_red()

    net = outcome.payout - bet
    net_text = f"+{net:,}" if net >= 0 else f"{net:,}"

    embed = discord.Embed(
        title="INMU CASINO",
        description=f"{_build_slot_frame(r1, r2, r3)}\n\n{outcome.tier_label}",
        color=color,
    )
    embed.add_field(name="賭け金", value=f"**{bet:,}** <:tadocoin:1575197619569958942>", inline=True)
    embed.add_field(
        name="配当",
        value=f"**{outcome.payout:,}** <:tadocoin:1575197619569958942>（{outcome.multiplier_text}）",
        inline=True,
    )
    embed.add_field(name="収支", value=f"**{net_text}** <:tadocoin:1575197619569958942>", inline=True)
    embed.add_field(
        name="現在の所持数",
        value=f"**{new_balance:,}** タドコイン",
        inline=True,
    )
    embed.add_field(
        name="本日の特賞シンボル（当たれば100倍）",
        value=special_symbol,
        inline=True,
    )
    embed.set_footer(text=f"挑戦者: {user.display_name}")
    return embed


def build_leaderboard_embed(
    bot: YajuBot,
    guild: discord.Guild,
    category: str,
    *,
    user_id: int | None = None,
) -> discord.Embed:
    """指定カテゴリのリーダーボード Embed を生成する。"""
    label_map = dict(LEADERBOARD_CATEGORIES)
    title_label = label_map.get(category, "💰 タドコイン所持量")

    if category == "tadocoin":
        rows = bot.storage.get_tadocoin_leaderboard(guild.id, limit=10)
        embed = discord.Embed(
            title=f"🏆 リーダーボード：{title_label}",
            color=discord.Color.gold(),
        )
        if not rows:
            embed.description = "まだタドコインを持っている人がいないゾ。"
            return embed
        medals = ("🥇", "🥈", "🥉")
        lines = []
        for idx, (uid, balance) in enumerate(rows, start=1):
            prefix = medals[idx - 1] if idx <= 3 else f"**{idx}.**"
            lines.append(f"{prefix} <@{uid}> — **{balance:,}** <:tadocoin:1575197619569958942>")
        embed.description = "\n".join(lines)
        if user_id is not None:
            my_rank = bot.storage.get_tadocoin_user_rank(guild.id, user_id)
            if my_rank is not None:
                r, bal = my_rank
                embed.add_field(
                    name="あなたの順位",
                    value=f"**{r}位** — **{bal:,}** <:tadocoin:1575197619569958942>",
                    inline=False,
                )
            else:
                embed.add_field(name="あなたの順位", value="記録なし（0枚）", inline=False)
        return embed

    if category == "bump_rta":
        rows = bot.storage.get_bump_rta_leaderboard(guild.id, limit=10)
        embed = discord.Embed(
            title=f"🏆 リーダーボード：{title_label}",
            color=discord.Color.gold(),
        )
        if not rows:
            embed.description = "Bump RTA の記録はまだないゾ（通知から30秒以内の発火で記録）。"
            return embed
        medals = ("🥇", "🥈", "🥉")
        lines = []
        for idx, (uid, best_sec, cmd_type, rta_count) in enumerate(rows, start=1):
            prefix = medals[idx - 1] if idx <= 3 else f"**{idx}.**"
            cmd_label = {
                "bump": "/bump",
                "up": "/up",
                "dicoall": "Dicoall",
                "dcafe": "Dcafe",
            }.get(cmd_type, cmd_type)
            lines.append(
                f"{prefix} <@{uid}> — **{best_sec:.2f}秒**（`{cmd_label}` / {rta_count}回）"
            )
        embed.description = "\n".join(lines)
        if user_id is not None:
            my_rank = bot.storage.get_bump_rta_user_rank(guild.id, user_id)
            if my_rank is not None:
                r, best_sec, cmd_type, rta_count = my_rank
                cmd_label = {
                "bump": "/bump",
                "up": "/up",
                "dicoall": "Dicoall",
                "dcafe": "Dcafe",
            }.get(cmd_type, cmd_type)
                embed.add_field(
                    name="あなたの順位",
                    value=f"**{r}位** — **{best_sec:.2f}秒**（`{cmd_label}` / {rta_count}回）",
                    inline=False,
                )
            else:
                embed.add_field(name="あなたの順位", value="記録なし", inline=False)
        return embed

    if category.startswith("shinkei_"):
        diff_key = category.removeprefix("shinkei_")
        rows = bot.storage.get_shinkei_leaderboard(guild.id, diff_key, limit=10)
        embed = discord.Embed(
            title=f"🏆 リーダーボード：{title_label}",
            color=discord.Color.blurple(),
        )
        if not rows:
            embed.description = "この難易度のクリア記録はまだないゾ。"
            return embed
        medals = ("🥇", "🥈", "🥉")
        lines = []
        for idx, (uid, best_time, moves) in enumerate(rows, start=1):
            prefix = medals[idx - 1] if idx <= 3 else f"**{idx}.**"
            lines.append(
                f"{prefix} <@{uid}> — **{best_time:.2f}秒**（{moves}手）"
            )
        embed.description = "\n".join(lines)
        if user_id is not None:
            my_rank = bot.storage.get_shinkei_user_rank(guild.id, diff_key, user_id)
            if my_rank is not None:
                r, best_time, moves = my_rank
                embed.add_field(
                    name="あなたの順位",
                    value=f"**{r}位** — **{best_time:.2f}秒**（{moves}手）",
                    inline=False,
                )
            else:
                embed.add_field(name="あなたの順位", value="記録なし", inline=False)
        return embed

    return discord.Embed(title="🏆 リーダーボード", description="不明なカテゴリだゾ。")


class LeaderboardView(discord.ui.View):
    """リーダーボードの種類を切り替える View。"""

    def __init__(
        self, bot: YajuBot, guild: discord.Guild, current_category: str = "tadocoin"
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild
        options = [
            discord.SelectOption(
                label=label[:100],
                value=key,
                default=(key == current_category),
            )
            for key, label in LEADERBOARD_CATEGORIES
        ]
        select = discord.ui.Select(
            placeholder="表示するリーダーボードを選択",
            options=options,
            row=0,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not is_user_allowed_in_guild(
            interaction.user, self.bot.storage, self.guild.id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        values = interaction.data.get("values", []) if interaction.data else []
        category = values[0] if values else "tadocoin"
        new_view = LeaderboardView(self.bot, self.guild, current_category=category)
        try:
            await interaction.response.edit_message(
                embed=build_leaderboard_embed(
                    self.bot, self.guild, category, user_id=interaction.user.id
                ),
                view=new_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            new_view.stop()
        else:
            self.stop()


class TadocoinCog(commands.Cog):
    """タドコイン通貨・チャット報酬・スロット・リーダーボードを提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self._chat_cooldowns: dict[tuple[int, int], float] = {}
        self._slot_cooldowns: dict[tuple[int, int], float] = {}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if message.guild is None:
            if self.bot.storage.unmute_user_sub_notifications(message.author.id) > 0:
                try:
                    await message.channel.send(
                        "🔔 ロールの更新通知を再開したゾ。"
                    )
                except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
            return
        if self.bot.user is not None and self.bot.user in message.mentions:
            if self.bot.storage.unmute_user_sub_notifications(message.author.id) > 0:
                try:
                    await message.author.send(
                        "🔔 ロールの更新通知を再開したゾ。"
                    )
                except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass

        now = time.monotonic()
        key = (message.guild.id, message.author.id)
        last_awarded = self._chat_cooldowns.get(key)
        if last_awarded is not None and now - last_awarded < CHAT_REWARD_COOLDOWN_SECONDS:
            return

        settings = self.bot.storage.get_guild_settings(message.guild.id)
        if not is_user_allowed_in_guild(
            message.author, self.bot.storage, message.guild.id
        ):
            return
        excluded = set(settings.tadocoin_excluded_channel_ids)
        parent_id = getattr(message.channel, "parent_id", None)
        try:
            category_id = getattr(message.channel, "category_id", None)
        except discord.ClientException:
            category_id = None
        is_listed = (
            message.channel.id in excluded
            or (parent_id is not None and parent_id in excluded)
            or (category_id is not None and category_id in excluded)
        )
        is_blocked = (
            not is_listed
            if settings.tadocoin_excluded_channels_inverted
            else is_listed
        )
        if is_blocked:
            return

        self._chat_cooldowns[key] = now
        if len(self._chat_cooldowns) > 5000:
            cutoff = now - CHAT_REWARD_COOLDOWN_SECONDS
            stale = [k for k, ts in self._chat_cooldowns.items() if ts < cutoff]
            for k in stale:
                del self._chat_cooldowns[k]
            while len(self._chat_cooldowns) > 5000:
                del self._chat_cooldowns[next(iter(self._chat_cooldowns))]
        self.bot.storage.add_tadocoin(
            message.guild.id, message.author.id, CHAT_REWARD_AMOUNT
        )

    @app_commands.command(
        name="tadocoin",
        description="現在のタドコイン所持数を確認するゾ",
    )
    @app_commands.describe(member="確認したいメンバー（省略時は自分）")
    @app_commands.guild_only()
    async def tadocoin_balance(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        assert interaction.guild is not None
        target = member or interaction.user
        balance = self.bot.storage.get_tadocoin_balance(
            interaction.guild.id, target.id
        )
        embed = discord.Embed(
            title="<:tadocoin:1575197619569958942> タドコイン残高",
            description=f"{target.mention} の所持数: **{balance:,}** タドコイン",
            color=discord.Color.gold(),
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="slot",
        description="タドコインを賭けてサーバー絵文字スロットを回すゾ",
    )
    @app_commands.describe(bet=f"賭けるタドコインの枚数（{SLOT_MIN_BET}以上）")
    @app_commands.guild_only()
    async def slot(
        self,
        interaction: discord.Interaction,
        bet: app_commands.Range[int, SLOT_MIN_BET, 1_000_000],
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return

        if bet < SLOT_MIN_BET:
            await interaction.response.send_message(
                f"最低ベット額は **{SLOT_MIN_BET:,}** タドコインだゾ。",
                ephemeral=True,
            )
            return

        now = time.monotonic()
        now_wall = time.time()
        cooldown_key = (guild.id, interaction.user.id)
        last_used = self._slot_cooldowns.get(cooldown_key)
        if last_used is not None:
            remaining = SLOT_COOLDOWN_SECONDS - (now - last_used)
            if remaining > 0:
                await interaction.response.send_message(
                    f"冷えてるか～？（クールダウン中） あと **{remaining:.1f}秒** 待ってから回してくれよな～",
                    ephemeral=True,
                )
                return
        get_cd = getattr(self.bot.storage, "get_user_cooldown", None)
        if callable(get_cd):
            persisted = get_cd(guild.id, interaction.user.id, "slot")
            if persisted is not None and persisted[0] > now_wall:
                remaining = persisted[0] - now_wall
                await interaction.response.send_message(
                    f"冷えてるか～？（クールダウン中） あと **{remaining:.1f}秒** 待ってから回してくれよな～",
                    ephemeral=True,
                )
                return

        # defer 前にクールダウンを仮予約し、同時連打によるすり抜けを防止する
        self._slot_cooldowns[cooldown_key] = now
        if len(self._slot_cooldowns) > 5000:
            cutoff = now - SLOT_COOLDOWN_SECONDS
            stale = [k for k, ts in self._slot_cooldowns.items() if ts < cutoff]
            for k in stale:
                del self._slot_cooldowns[k]
            while len(self._slot_cooldowns) > 5000:
                del self._slot_cooldowns[next(iter(self._slot_cooldowns))]

        def _restore_slot_cooldown() -> None:
            if self._slot_cooldowns.get(cooldown_key) == now:
                if last_used is None:
                    self._slot_cooldowns.pop(cooldown_key, None)
                else:
                    self._slot_cooldowns[cooldown_key] = last_used

        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            _restore_slot_cooldown()
            return

        symbols = select_slot_symbols(guild)
        forced_outcome = getattr(self.bot, "debug_next_slot_outcome", None)
        if forced_outcome is not None:
            self.bot.debug_next_slot_outcome = None
        outcome = evaluate_slot_spin(symbols, bet, forced_outcome=forced_outcome)
        r1, r2, r3 = outcome.reels
        play_atomic_status = getattr(
            self.bot.storage, "try_play_slot_atomic_status", None
        )
        play_atomic = getattr(self.bot.storage, "try_play_slot_atomic", None)
        slot_status: str | None = None
        cooldown_until: float | None = None
        if callable(play_atomic_status):
            res = play_atomic_status(
                guild.id,
                interaction.user.id,
                bet,
                outcome.payout,
                time.time() + SLOT_COOLDOWN_SECONDS,
            )
            if isinstance(res, tuple) and len(res) >= 3:
                slot_status, new_balance, cooldown_until = res[0], res[1], res[2]
            else:
                slot_status, new_balance = res
            ok = slot_status == "ok"
            current_balance = new_balance
        elif callable(play_atomic):
            ok, new_balance = play_atomic(
                guild.id,
                interaction.user.id,
                bet,
                outcome.payout,
                time.time() + SLOT_COOLDOWN_SECONDS,
            )
            current_balance = new_balance
        else:
            ok, current_balance = self.bot.storage.try_spend_tadocoin(
                guild.id, interaction.user.id, bet
            )
            if ok:
                set_cd = getattr(self.bot.storage, "set_user_cooldown", None)
                if callable(set_cd):
                    set_cd(
                        guild.id,
                        interaction.user.id,
                        "slot",
                        time.time() + SLOT_COOLDOWN_SECONDS,
                    )
                new_balance = (
                    self.bot.storage.add_tadocoin(
                        guild.id, interaction.user.id, outcome.payout
                    )
                    if outcome.payout > 0
                    else current_balance
                )
            else:
                new_balance = current_balance

        if not ok:
            if forced_outcome is not None and getattr(self.bot, "debug_next_slot_outcome", None) is None:
                self.bot.debug_next_slot_outcome = forced_outcome
            _restore_slot_cooldown()
            try:
                await interaction.delete_original_response()
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            if slot_status == "cooldown":
                rem_sec: float | None = None
                now_check = time.time()
                if isinstance(cooldown_until, (int, float)) and cooldown_until > now_check:
                    rem_sec = float(cooldown_until) - now_check
                else:
                    get_cd_after = getattr(self.bot.storage, "get_user_cooldown", None)
                    if callable(get_cd_after):
                        persisted_after = get_cd_after(guild.id, interaction.user.id, "slot")
                        if persisted_after is not None and persisted_after[0] > now_check:
                            rem_sec = float(persisted_after[0]) - now_check
                if rem_sec is not None:
                    fail_msg = f"冷えてるか～？（クールダウン中） あと **{rem_sec:.1f}秒** 待ってから回してくれよな～"
                else:
                    fail_msg = "冷えてるか～？（クールダウン中） 少し待ってから回してくれよな～"
            elif slot_status == "closed":
                fail_msg = "現在データ保存領域が停止中のため利用できないゾ。"
            else:
                fail_msg = f"タドコインが足りないゾ！（賭け金: **{bet:,}** / 所持数: **{current_balance:,}**）"
            try:
                await asyncio.wait_for(interaction.followup.send(
                    fail_msg,
                    ephemeral=True,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            return

        # forced_outcome は消費済み

        spin_pool = [str(e) for e in guild.emojis if e.available] or symbols

        def _spin_emoji() -> str:
            return random.choice(spin_pool)

        try:
            # 演出 1: 全リール回転開始
            await safe_discord_call(
                lambda: interaction.edit_original_response(
                    embed=build_slot_spin_embed(
                        interaction.user,
                        bet,
                        _spin_emoji(),
                        _spin_emoji(),
                        _spin_emoji(),
                        "イキますよ〜イクイク",
                    )
                ),
                context="tadocoin.slot_1",
            )

            await asyncio.sleep(0.85)
            # 演出 2: 第1リール停止
            await safe_discord_call(
                lambda: interaction.edit_original_response(
                    embed=build_slot_spin_embed(
                        interaction.user,
                        bet,
                        r1,
                        _spin_emoji(),
                        _spin_emoji(),
                        "いいよ、来いよ！",
                    )
                ),
                context="tadocoin.slot_2",
            )

            await asyncio.sleep(0.85)
            # 演出 3: 第2リール停止（同じ絵柄ならリーチ演出！）
            if r1 == r2:
                await safe_discord_call(
                    lambda: interaction.edit_original_response(
                        embed=build_slot_spin_embed(
                            interaction.user,
                            bet,
                            r1,
                            r2,
                            "⚡",
                            "アーイキソ",
                            color=discord.Color.orange(),
                        )
                    ),
                    context="tadocoin.slot_3_reach",
                )
                await asyncio.sleep(1.35)
            else:
                await safe_discord_call(
                    lambda: interaction.edit_original_response(
                        embed=build_slot_spin_embed(
                            interaction.user,
                            bet,
                            r1,
                            r2,
                            _spin_emoji(),
                            "出…出ますよ…",
                        )
                    ),
                    context="tadocoin.slot_3",
                )
                await asyncio.sleep(0.75)

            # 演出 4: 最終結果表示
            await safe_discord_call(
                lambda: interaction.edit_original_response(
                    embed=build_slot_result_embed(
                        interaction.user,
                        bet,
                        outcome,
                        new_balance,
                        symbols[0],
                    )
                ),
                context="tadocoin.slot_result",
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            pass

    @app_commands.command(
        name="leaderboard",
        description="タドコイン所持数や神経衰弱タイムなどのリーダーボードを見るゾ",
    )
    @app_commands.describe(category="最初に表示するランキングの種類")
    @app_commands.choices(
        category=[
            app_commands.Choice(name=label, value=key)
            for key, label in LEADERBOARD_CATEGORIES
        ]
    )
    @app_commands.guild_only()
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        category: str = "tadocoin",
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        embed = build_leaderboard_embed(
            self.bot, guild, category, user_id=interaction.user.id
        )
        view = LeaderboardView(self.bot, guild, current_category=category)
        await interaction.response.send_message(embed=embed, view=view)

    @app_commands.command(
        name="tatsu_migrate",
        description="自分の Tatsu サーバーポイントをタドコイン（×15）へ移行するゾ（1人1回限り）",
    )
    @app_commands.guild_only()
    async def tatsu_migrate(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if not is_user_allowed_in_guild(interaction.user, self.bot.storage, guild.id):
            await interaction.response.send_message(
                "現在このサーバーでは一般ユーザーによる機能使用が制限されているゾ。",
                ephemeral=True,
            )
            return
        settings = self.bot.storage.get_guild_settings(guild.id)
        if not settings.tatsu_migration_enabled:
            await interaction.response.send_message(
                "現在、このサーバーでは Tatsu ポイント移行の受付が停止中だゾ。",
                ephemeral=True,
            )
            return
        api_key = self.bot.config.tatsu_api_key
        if not api_key:
            await interaction.response.send_message(
                "Tatsu API キーが設定されていないため、現在この機能は利用できないゾ。",
                ephemeral=True,
            )
            return

        existing = self.bot.storage.get_tatsu_migration(guild.id, interaction.user.id)
        if existing is not None:
            pts, granted, migrated_at = existing
            await interaction.response.send_message(
                f"すでに Tatsu ポイント移行を実行済みだゾ（1人1回まで）。\n"
                f"• 移行ポイント: **{pts:,}** pt → **{granted:,}** タドコイン（{migrated_at}）",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            points = await fetch_tatsu_guild_points(
                api_key, guild.id, interaction.user.id
            )
        except TatsuApiError as exc:
            await asyncio.wait_for(interaction.followup.send(exc.message, ephemeral=True), timeout=15.0)
            return

        if points <= 0:
            await asyncio.wait_for(interaction.followup.send(
                "移行可能な Tatsu サーバーポイントがないゾ（現在 **0** pt）。\n"
                "※ 1回限りの実行権は消費されていないゾ。",
                ephemeral=True,
            ), timeout=15.0)
            return

        preview_granted = points * TATSU_MIGRATE_MULTIPLIER
        embed = discord.Embed(
            title="🔄 Tatsu サーバーポイント → タドコイン移行確認",
            description=(
                "自分自身の Tatsu サーバーポイントをタドコインへ移行するゾ。\n"
                "⚠️ **注意事項**:\n"
                "• 実行は **1人1回限り** です（取り消し不可）\n"
                "• 移行実行時、Tatsu 側のサーバーポイントから移行分が **減算（0化）** されます\n"
                "• 確定時の最新残高に対して **15倍** のタドコインが付与されます"
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="現在の Tatsu サーバーポイント",
            value=f"**{points:,}** pt",
            inline=True,
        )
        embed.add_field(
            name="付与予定タドコイン（×15）",
            value=f"**{preview_granted:,}** <:tadocoin:1575197619569958942>",
            inline=True,
        )
        view = TatsuMigrateConfirmView(self.bot, guild.id, interaction.user.id)
        await asyncio.wait_for(interaction.followup.send(embed=embed, view=view, ephemeral=True), timeout=15.0)

    async def cog_load(self) -> None:
        if not self.sub_billing_loop.is_running():
            self.sub_billing_loop.start()

    async def cog_unload(self) -> None:
        if self.sub_billing_loop.is_running():
            self.sub_billing_loop.cancel()

    @commands.Cog.listener("on_interaction")
    async def _handle_sub_mute_button(self, interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id", ""))
        if not custom_id.startswith("sub_mute:"):
            return
        parts = custom_id.split(":")
        if len(parts) != 4:
            return
        try:
            guild_id, user_id, role_id = int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            return
        if interaction.user.id != user_id:
            try:
                await interaction.response.send_message(
                    "本人のみ操作できるゾ。", ephemeral=True
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            return
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return
        # DM 上やキャッシュ陳腐化時でも最新ロールで管理者判定を行うため _fetch_fresh_member を使用する
        check_user: discord.abc.User = interaction.user
        target_guild = (
            interaction.guild
            if interaction.guild is not None and interaction.guild.id == guild_id
            else self.bot.get_guild(guild_id)
        )
        if target_guild is not None:
            resolved = await _fetch_fresh_member(
                target_guild, interaction.user, allow_fallback=True
            )
            if resolved is not None:
                check_user = resolved
        if not is_user_allowed_in_guild(check_user, self.bot.storage, guild_id):
            try:
                await asyncio.wait_for(interaction.followup.send(
                    "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                    ephemeral=True,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            return
        self.bot.storage.set_sub_notify_muted(
            guild_id, user_id, True, role_id=role_id
        )
        disabled_view = discord.ui.View(timeout=None)
        disabled_view.add_item(
            discord.ui.Button(
                label="ミュート済み",
                style=discord.ButtonStyle.secondary,
                custom_id=custom_id,
                disabled=True,
            )
        )
        try:
            await interaction.edit_original_response(view=disabled_view)
            await asyncio.wait_for(interaction.followup.send(
                "更新通知をミュートしたゾ。（残高不足で更新が解除されるか、Bot に何かメッセージを送ると再開するゾ）",
                ephemeral=True,
            ), timeout=15.0)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            pass
        finally:
            disabled_view.stop()

    @tasks.loop(minutes=10)
    async def sub_billing_loop(self) -> None:
        recover_fn = getattr(
            self.bot, "recover_pending_role_purchase_escrows", None
        )
        if callable(recover_fn):
            try:
                async with _get_sub_billing_run_lock(self.bot):
                    if getattr(self.bot, "_resetting_storage", False) is not True:
                        await recover_fn(min_age_seconds=60)
            except Exception:
                logger.exception("未精算ロール購入エスクローの定期リカバリでエラーが発生しました。")
        try:
            await process_sub_role_billing(self.bot, force=False)
        except Exception:
            logger.exception("サブスクロール定期課金ループでエラーが発生しました。")

    @sub_billing_loop.before_loop
    async def _before_billing_loop(self) -> None:
        await self.bot.wait_until_ready()


class SubNotifyMuteView(discord.ui.View):
    """DM 通知に添付するステートレスな更新通知ミュートボタン View（メモリリーク防止）。"""

    def __init__(
        self, bot: YajuBot, guild_id: int, user_id: int, role_id: int
    ) -> None:
        # timeout=0 ではなくコールバック未登録の custom_id ボタンを使うことで ViewStore への永久登録を防ぐ
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.role_id = role_id
        self.add_item(
            discord.ui.Button(
                label="ミュート",
                style=discord.ButtonStyle.secondary,
                custom_id=f"sub_mute:{guild_id}:{user_id}:{role_id}",
            )
        )


async def _send_sub_dm(
    bot: YajuBot,
    guild: discord.Guild | None,
    user_id: int,
    *,
    embed: discord.Embed,
    view: discord.ui.View | None = None,
) -> None:
    target: discord.abc.Messageable | None = (
        guild.get_member(user_id) if guild is not None else None
    )
    if target is None:
        target = bot.get_user(user_id)
    if target is None:
        target = await safe_discord_call(
            lambda: bot.fetch_user(user_id),
            context="tadocoin.fetch_user",
        )
        if target is None:
            return
    if view is not None:
        await safe_discord_call(
            lambda: target.send(embed=embed, view=view),  # type: ignore[union-attr]
            context="tadocoin.sub_dm",
        )
    else:
        await safe_discord_call(
            lambda: target.send(embed=embed),  # type: ignore[union-attr]
            context="tadocoin.sub_dm",
        )


async def process_sub_role_billing(
    bot: YajuBot,
    *,
    force: bool = False,
    guild_id: int | None = None,
) -> tuple[int, int, int]:
    """サブスクロールの週次引き落とし（または強制引き落とし）を実行する。

    戻り値: (更新件数, 残高不足等で剥奪・中止した件数, スキップ件数)
    """
    async with _get_sub_billing_run_lock(bot):
        now_ts = int(time.time())
        if force:
            targets = bot.storage.get_all_subscriptions(guild_id=guild_id)
        else:
            due_targets = bot.storage.get_due_subscriptions(now_ts, guild_id=guild_id)
            get_orphaned = getattr(bot.storage, "get_orphaned_subscriptions", None)
            orphan_targets = (
                get_orphaned(guild_id=guild_id) if callable(get_orphaned) else []
            )
            # sub_role_plans 上で危険権限化・特権化・削除されたロールの契約も期限前に剥奪対象へ合流させる
            all_subs = bot.storage.get_all_subscriptions(guild_id=guild_id)
            disallowed_targets: list[tuple[int, int, int, int]] = []
            guild_disallowed_rids: dict[int, set[int]] = {}
            for sub_gid, _sub_uid, sub_rid, _sub_next in all_subs:
                if sub_gid not in guild_disallowed_rids:
                    disallowed_set: set[int] = set()
                    g = bot.get_guild(sub_gid)
                    if g is not None and getattr(g, "unavailable", False) is not True:
                        gs = bot.storage.get_guild_settings(sub_gid)
                        priv_ids = (
                            set(gs.admin_role_ids)
                            | set(gs.stage_mod_role_ids)
                            | set(gs.proxy_role_ids)
                        )
                        plan_rids = set(bot.storage.get_sub_role_plans(sub_gid).keys())
                        for p_rid in plan_rids:
                            p_role = g.get_role(p_rid)
                            if (
                                p_role is None
                                or p_rid in priv_ids
                                or inspect_self_role(p_role, guild=g).is_blocked
                            ):
                                disallowed_set.add(p_rid)
                    guild_disallowed_rids[sub_gid] = disallowed_set
                if sub_rid in guild_disallowed_rids[sub_gid]:
                    disallowed_targets.append((sub_gid, _sub_uid, sub_rid, _sub_next))
            seen_keys: set[tuple[int, int, int]] = set()
            targets = []
            for item in (*due_targets, *orphan_targets, *disallowed_targets):
                tkey = (item[0], item[1], item[2])
                if tkey not in seen_keys:
                    seen_keys.add(tkey)
                    targets.append(item)
        renewed = 0
        revoked = 0
        skipped = 0
        pending_dms: list[tuple[discord.Guild, int, discord.Embed, discord.ui.View | None]] = []

        for gid, uid, rid, _next_ts in targets:
            now_ts = int(time.time())
            lock = _get_sub_role_lock(gid, uid)
            async with lock:
                if getattr(bot.storage, "is_closed", False):
                    break
                subs = bot.storage.get_user_subscriptions(gid, uid)
                if rid not in subs:
                    continue
                current_next_ts = subs[rid]
                if getattr(bot.storage, "is_closed", False):
                    break
                plans = bot.storage.get_sub_role_plans(gid)
                cost = plans.get(rid)
                is_orphaned_plan = cost is None or cost <= 0

                guild = bot.get_guild(gid)
                if guild is None or getattr(guild, "unavailable", False) is True:
                    if not force and not is_orphaned_plan and current_next_ts > now_ts:
                        continue
                    skipped += 1
                    continue
                role = guild.get_role(rid)

                if role is None:
                    if bot.storage.unsubscribe_user_role(gid, uid, rid) is False:
                        break
                    revoked += 1
                    continue

                guild_settings = bot.storage.get_guild_settings(gid)
                privileged_ids = (
                    set(guild_settings.admin_role_ids)
                    | set(guild_settings.stage_mod_role_ids)
                    | set(guild_settings.proxy_role_ids)
                )
                is_disallowed_role = inspect_self_role(role, guild=guild).is_blocked or (
                    rid in privileged_ids
                )
                if (
                    not force
                    and not is_orphaned_plan
                    and not is_disallowed_role
                    and current_next_ts > now_ts
                ):
                    continue

                # 脱退済みメンバーへの継続課金や手動剥奪後の空課金を防ぐため API で最新在籍・所持を確認する
                try:
                    member = await asyncio.wait_for(guild.fetch_member(uid), timeout=15.0)
                except discord.NotFound:
                    member = None
                except (
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    skipped += 1
                    continue

                if getattr(bot.storage, "is_closed", False):
                    break

                if member is None:
                    if bot.storage.unsubscribe_user_role(gid, uid, rid) is False:
                        break
                    revoked += 1
                    continue

                # fetch_member 待機中のプラン削除・価格変更・特権化・危険権限化を再検証（TOCTOU対策）
                plans = bot.storage.get_sub_role_plans(gid)
                cost = plans.get(rid)
                is_orphaned_plan = cost is None or cost <= 0
                role = guild.get_role(rid)
                if role is None:
                    if bot.storage.unsubscribe_user_role(gid, uid, rid) is False:
                        break
                    revoked += 1
                    continue
                guild_settings = bot.storage.get_guild_settings(gid)
                privileged_ids = (
                    set(guild_settings.admin_role_ids)
                    | set(guild_settings.stage_mod_role_ids)
                    | set(guild_settings.proxy_role_ids)
                )
                is_disallowed_role = inspect_self_role(role, guild=guild).is_blocked or (
                    rid in privileged_ids
                )
                if getattr(bot.storage, "is_closed", False):
                    break

                if is_orphaned_plan or is_disallowed_role:
                    is_purchased = rid in bot.storage.get_user_purchased_roles(gid, uid)
                    if (is_disallowed_role or not is_purchased) and any(
                        r.id == rid for r in member.roles
                    ):
                        try:
                            await asyncio.wait_for(
                                member.remove_roles(
                                    role,
                                    reason="危険権限または特権ロール化のため解除"
                                    if is_disallowed_role
                                    else "ロール購入終了のため解除",
                                ),
                                timeout=15.0,
                            )
                        except discord.Forbidden:
                            logger.warning(
                                "廃止・特権化サブスクロールの剥奪権限が不足しているため契約のみ解除します (guild=%s, user=%s, role=%s)",
                                gid,
                                uid,
                                rid,
                            )
                        except (
                            discord.HTTPException,
                            discord.RateLimited,
                            aiohttp.ClientError,
                            TimeoutError,
                        ):
                            skipped += 1
                            continue
                    if bot.storage.unsubscribe_user_role(gid, uid, rid) is False:
                        break
                    revoked += 1
                    continue

                if not force and current_next_ts > now_ts:
                    continue

                if not any(r.id == rid for r in member.roles):
                    if bot.storage.unsubscribe_user_role(gid, uid, rid) is False:
                        break
                    revoked += 1
                    continue

                # Botのロール順位逆転・権限不足で解約不能なロールへの継続課金を防止
                bot_member = getattr(guild, "me", None)
                if bot_member is not None:
                    bot_perms = getattr(bot_member, "guild_permissions", None)
                    bot_top = getattr(bot_member, "top_role", None)
                    try:
                        cannot_manage = (
                            (bot_perms is not None and not getattr(bot_perms, "manage_roles", True))
                            or (bot_top is not None and role >= bot_top)
                        )
                    except TypeError:
                        cannot_manage = False
                    if cannot_manage:
                        logger.warning(
                            "Botの権限・ロール順位不足により管理不能なサブスクロールの課金をスキップします (guild=%s, user=%s, role=%s)",
                            gid,
                            uid,
                            rid,
                        )
                        skipped += 1
                        continue

                if force:
                    new_next_ts = now_ts + SUB_ROLE_BILLING_SECONDS
                else:
                    missed_periods = (
                        max(0, (now_ts - current_next_ts) // SUB_ROLE_BILLING_SECONDS)
                        + 1
                    )
                    new_next_ts = current_next_ts + missed_periods * SUB_ROLE_BILLING_SECONDS
                renew_status_fn = getattr(
                    bot.storage, "try_renew_subscription_billing_status", None
                )
                if callable(renew_status_fn):
                    renew_status, new_bal = renew_status_fn(
                        gid,
                        uid,
                        rid,
                        cost,
                        new_next_ts,
                        expected_next_billing_ts=current_next_ts,
                        verify_plan=True,
                    )
                else:
                    ok_legacy, new_bal = bot.storage.try_renew_subscription_billing(
                        gid,
                        uid,
                        rid,
                        cost,
                        new_next_ts,
                        expected_next_billing_ts=current_next_ts,
                    )
                    renew_status = "ok" if ok_legacy else "insufficient"

                if renew_status == "ok":
                    renewed += 1
                    if not bot.storage.is_sub_notify_muted(gid, uid, role_id=rid):
                        guild_name = guild.name
                        role_name = role.name
                        dm_embed = discord.Embed(
                            title="ロール更新通知",
                            description=(
                                f"**{guild_name}** のロール **{role_name}** を更新したゾ\n"
                                f"引き落とし: **-{cost:,}** <:tadocoin:1575197619569958942> / 残高: **{new_bal:,}** <:tadocoin:1575197619569958942>\n"
                                f"次回更新: <t:{new_next_ts}:R>"
                            ),
                            color=discord.Color.gold(),
                        )
                        mute_view = SubNotifyMuteView(bot, gid, uid, rid)
                        pending_dms.append((guild, uid, dm_embed, mute_view))
                    continue
                if renew_status == "closed":
                    skipped += 1
                    break
                if renew_status != "insufficient":
                    # 更新競合（別処理で更新/解約済み等）や不正コスト時は誤剥奪せずスキップする
                    skipped += 1
                    continue

                # 残高不足 -> ロール剥奪後に引き落とし中止（一時エラー時は契約を残して次回再試行、Forbidden時は無限課金防止のため契約解除）
                role_removed_ok = True
                if member is not None:
                    try:
                        await asyncio.wait_for(
                            member.remove_roles(role, reason="タドコイン残高不足"),
                            timeout=15.0,
                        )
                    except discord.Forbidden:
                        role_removed_ok = False
                        logger.warning(
                            "残高不足サブスクロールの剥奪権限が不足しているため契約を解除して課金を停止します (guild=%s, user=%s, role=%s)",
                            gid,
                            uid,
                            rid,
                        )
                    except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                        skipped += 1
                        continue
                if bot.storage.unsubscribe_user_role(gid, uid, rid) is False:
                    logger.warning(
                        "DBクローズにより残高不足サブスク契約の解除を記録できませんでした (guild=%s, user=%s, role=%s)",
                        gid,
                        uid,
                        rid,
                    )
                    break
                guild_name = guild.name
                role_name = role.name
                revoke_desc = (
                    f"**{guild_name}** のロール **{role_name}** は、タドコイン残高不足（必要: **{cost:,}** / 残高: **{new_bal:,}**）のため剥奪し、以降の引き落としを中止したゾ。\n"
                    f"しかし、修行やってます。いつの日か世界を救うと信じて。"
                    if role_removed_ok
                    else f"**{guild_name}** のロール **{role_name}** は、タドコイン残高不足（必要: **{cost:,}** / 残高: **{new_bal:,}**）のため以降の引き落としを中止したゾ（Bot権限不足のためロール自体は管理者に剥奪を依頼してくれよな～）。"
                )
                revoke_embed = discord.Embed(
                    title="⚠️ ロール更新止まっちゃっ...たぁ！",
                    description=revoke_desc,
                    color=discord.Color.red(),
                )
                pending_dms.append((guild, uid, revoke_embed, None))
                revoked += 1

    # ロック解放後にDM通知を送信する（外部API遅延によるロック占有を防止）
    for dm_guild, dm_uid, dm_embed, dm_view in pending_dms:
        try:
            await _send_sub_dm(bot, dm_guild, dm_uid, embed=dm_embed, view=dm_view)
        finally:
            if dm_view is not None:
                dm_view.stop()

    return (renewed, revoked, skipped)


async def revoke_deleted_sub_role(
    bot: YajuBot, guild_id: int, role_id: int
) -> None:
    """プラン削除時に該当ロールの既存サブスク契約とロール付与を解除する。"""
    if getattr(bot.storage, "is_closed", False):
        return
    guild = bot.get_guild(guild_id)
    if guild is None or getattr(guild, "unavailable", False) is True:
        return
    role = guild.get_role(role_id)
    for gid, uid, rid, _next_ts in bot.storage.get_all_subscriptions(guild_id=guild_id):
        if rid != role_id:
            continue
        if getattr(bot.storage, "is_closed", False):
            return
        lock = _get_sub_role_lock(gid, uid)
        async with lock:
            if getattr(bot.storage, "is_closed", False):
                return
            if role_id in bot.storage.get_sub_role_plans(gid):
                return
            subs = bot.storage.get_user_subscriptions(gid, uid)
            if rid not in subs:
                continue
            if guild is None or getattr(guild, "unavailable", False) is True:
                continue
            if role is None:
                bot.storage.unsubscribe_user_role(gid, uid, rid)
                continue
            try:
                member = await asyncio.wait_for(guild.fetch_member(uid), timeout=15.0)
            except discord.NotFound:
                bot.storage.unsubscribe_user_role(gid, uid, rid)
                continue
            except (
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                continue
            if getattr(bot.storage, "is_closed", False) is True or getattr(bot, "_closing", False) is True:
                return
            if role_id in bot.storage.get_sub_role_plans(gid):
                return
            if (
                rid not in bot.storage.get_user_purchased_roles(gid, uid)
                and any(r.id == rid for r in member.roles)
            ):
                try:
                    await asyncio.wait_for(
                        member.remove_roles(role, reason="サブスクロールプラン削除のため解除"),
                        timeout=15.0,
                    )
                except (
                    discord.Forbidden,
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    continue
            if bot.storage.unsubscribe_user_role(gid, uid, rid) is False:
                return


SUB_ROLE_PAGE_SIZE = 10


def build_sub_role_embed(
    guild: discord.Guild,
    plans: dict[int, int],
    subs: dict[int, int],
    balance: int,
    *,
    status_note: str | None = None,
    page: int = 0,
    page_size: int = SUB_ROLE_PAGE_SIZE,
) -> discord.Embed:
    """ユーザー向けロール一覧 Embed を生成する。"""
    embed = discord.Embed(
        title="ロール購入、しよう！（週次更新）",
        description=(
            "タドコインを毎週消費してロールを維持できるゾ。\n"
            "下の選択メニューから加入・解約を切り替えられるゾ（更新時に残高不足だとロールが消去され引き落としは中止されるゾ）。"
        ),
        color=discord.Color.gold(),
    )
    embed.add_field(
        name="現在の所持タドコイン",
        value=f"**{balance:,}** <:tadocoin:1575197619569958942>",
        inline=False,
    )
    lines: list[str] = []
    for rid, cost in plans.items():
        role = guild.get_role(rid)
        if role is None:
            continue
        if rid in subs:
            next_ts = subs[rid]
            lines.append(
                f"✅ {role.mention} — **{cost:,}** タドコイン/週（次回引き落とし: <t:{next_ts}:R>）"
            )
        else:
            lines.append(f"⬜ {role.mention} — **{cost:,}** タドコイン/週（未加入）")
    total_pages = max(1, (len(lines) + page_size - 1) // page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    field_name = (
        f"プラン一覧（ページ {clamped_page + 1}/{total_pages}）"
        if total_pages > 1
        else "プラン一覧"
    )
    if not lines:
        embed.add_field(name=field_name, value="有効なロールがありません", inline=False)
    else:
        page_lines = lines[clamped_page * page_size : (clamped_page + 1) * page_size]
        chunks: list[str] = []
        cur_lines: list[str] = []
        cur_len = 0
        for line in page_lines:
            next_len = cur_len + len(line) + (1 if cur_lines else 0)
            if cur_lines and next_len > 950:
                chunks.append("\n".join(cur_lines))
                cur_lines = [line]
                cur_len = len(line)
            else:
                cur_lines.append(line)
                cur_len = next_len
        if cur_lines:
            chunks.append("\n".join(cur_lines))
        for idx, chunk in enumerate(chunks):
            embed.add_field(
                name=field_name if idx == 0 else f"{field_name}（続き）",
                value=chunk,
                inline=False,
            )
    if status_note:
        embed.add_field(name="処理結果", value=status_note, inline=False)
    return embed


class SubRoleView(discord.ui.View):
    """ユーザーがサブスクロールへ加入・解約する View。"""

    PAGE_SIZE = SUB_ROLE_PAGE_SIZE

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        if isinstance(error, discord.NotFound) and getattr(error, "code", None) == 10062:
            logger.debug("サブスクロールパネルの応答期限が切れました (10062)。")
            return
        if isinstance(error, discord.RateLimited) or (
            isinstance(error, discord.HTTPException)
            and getattr(error, "status", None) == 429
        ):
            logger.warning("サブスクロールパネルがレート制限されました: %s", error)
            msg = "レート制限冷えてるか～？ちょっと待ってからやり直してくれよな～頼むよ～"
        else:
            logger.exception(
                "サブスクロール View (%s) の処理中にエラーが発生しました。",
                type(self).__name__,
                exc_info=error,
            )
            msg = "サブスクロールの処理中にエラーが発生したゾ。時間をおいて再度試してくれよな～"
        try:
            if interaction.response.is_done():
                await asyncio.wait_for(interaction.followup.send(msg, ephemeral=True), timeout=15.0)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except (
            discord.NotFound,
            discord.HTTPException,
            discord.RateLimited,
            aiohttp.ClientError,
            TimeoutError,
        ):
            pass

    def __init__(
        self,
        bot: YajuBot,
        guild: discord.Guild,
        user_id: int,
        plans: dict[int, int],
        subs: dict[int, int],
        *,
        page: int = 0,
        on_back: Callable[[discord.Interaction], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild
        self.user_id = user_id
        self.on_back = on_back

        valid_entries: list[tuple[int, discord.Role, int]] = []
        for rid, cost in plans.items():
            role = guild.get_role(rid)
            if role is not None:
                valid_entries.append((rid, role, cost))
        total_pages = max(1, (len(valid_entries) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = max(0, min(page, total_pages - 1))
        chunk = valid_entries[
            self.page * self.PAGE_SIZE : (self.page + 1) * self.PAGE_SIZE
        ]

        options: list[discord.SelectOption] = []
        for rid, role, cost in chunk:
            is_sub = rid in subs
            options.append(
                discord.SelectOption(
                    label=f"{'解約: ' if is_sub else '加入: '}{role.name}"[:100],
                    description=f"週額 {cost:,} タドコイン",
                    value=f"{'leave' if is_sub else 'join'}:{rid}:{cost}",
                )
            )
        if options:
            select = discord.ui.Select(
                placeholder="購入・解除するロールを選択",
                options=options,
                min_values=1,
                max_values=1,
                row=0,
            )
            select.callback = self._on_select
            self.add_item(select)

        if total_pages > 1:
            prev_btn = discord.ui.Button(
                label="◀ 前へ",
                style=discord.ButtonStyle.secondary,
                disabled=self.page <= 0,
                row=1,
            )
            prev_btn.callback = self._on_prev_page
            self.add_item(prev_btn)

            next_btn = discord.ui.Button(
                label="次へ ▶",
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= total_pages - 1,
                row=1,
            )
            next_btn.callback = self._on_next_page
            self.add_item(next_btn)

        if on_back is not None:
            back_btn = discord.ui.Button(
                label="◀ メニューに戻る",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            back_btn.callback = self._on_back_click
            self.add_item(back_btn)

    async def _on_prev_page(self, interaction: discord.Interaction) -> None:
        if (
            interaction.guild is None
            or not isinstance(interaction.user, discord.Member)
            or interaction.user.id != self.user_id
        ):
            await interaction.response.send_message(
                "このパネルは操作できないゾ。", ephemeral=True
            )
            return
        if not is_user_allowed_in_guild(
            interaction.user, self.bot.storage, interaction.guild.id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        lock = _get_sub_role_lock(interaction.guild.id, self.user_id)
        if lock.locked() or self.is_finished():
            await interaction.response.defer()
            return
        async with lock:
            if self.is_finished():
                await interaction.response.defer()
                return
            plans = self.bot.storage.get_sub_role_plans(interaction.guild.id)
            subs = self.bot.storage.get_user_subscriptions(interaction.guild.id, self.user_id)
            balance = self.bot.storage.get_tadocoin_balance(interaction.guild.id, self.user_id)
            next_view = SubRoleView(
                self.bot,
                interaction.guild,
                self.user_id,
                plans,
                subs,
                page=self.page - 1,
                on_back=self.on_back,
            )
            try:
                await asyncio.wait_for(
                    interaction.response.edit_message(
                        embed=build_sub_role_embed(
                            interaction.guild, plans, subs, balance, page=next_view.page
                        ),
                        view=next_view,
                    ),
                    timeout=15.0,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.stop()

    async def _on_next_page(self, interaction: discord.Interaction) -> None:
        if (
            interaction.guild is None
            or not isinstance(interaction.user, discord.Member)
            or interaction.user.id != self.user_id
        ):
            await interaction.response.send_message(
                "このパネルは操作できないゾ。", ephemeral=True
            )
            return
        if not is_user_allowed_in_guild(
            interaction.user, self.bot.storage, interaction.guild.id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        lock = _get_sub_role_lock(interaction.guild.id, self.user_id)
        if lock.locked() or self.is_finished():
            await interaction.response.defer()
            return
        async with lock:
            if self.is_finished():
                await interaction.response.defer()
                return
            plans = self.bot.storage.get_sub_role_plans(interaction.guild.id)
            subs = self.bot.storage.get_user_subscriptions(interaction.guild.id, self.user_id)
            balance = self.bot.storage.get_tadocoin_balance(interaction.guild.id, self.user_id)
            next_view = SubRoleView(
                self.bot,
                interaction.guild,
                self.user_id,
                plans,
                subs,
                page=self.page + 1,
                on_back=self.on_back,
            )
            try:
                await asyncio.wait_for(
                    interaction.response.edit_message(
                        embed=build_sub_role_embed(
                            interaction.guild, plans, subs, balance, page=next_view.page
                        ),
                        view=next_view,
                    ),
                    timeout=15.0,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.stop()

    async def _on_back_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return
        if interaction.guild is not None and not is_user_allowed_in_guild(
            interaction.user, self.bot.storage, interaction.guild.id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        if interaction.guild is not None:
            lock = _get_sub_role_lock(interaction.guild.id, self.user_id)
            if lock.locked() or self.is_finished():
                await interaction.response.defer()
                return
            async with lock:
                if self.is_finished():
                    try:
                        await interaction.response.defer()
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                if self.on_back is not None:
                    try:
                        await asyncio.wait_for(self.on_back(interaction), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    if interaction.response.is_done():
                        self.stop()
            return
        if self.on_back is not None:
            await self.on_back(interaction)
            if interaction.response.is_done():
                self.stop()

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if (
            interaction.guild is None
            or not isinstance(interaction.user, discord.Member)
            or interaction.user.id != self.user_id
        ):
            await interaction.response.send_message(
                "このパネルは操作できないゾ。", ephemeral=True
            )
            return
        if not is_user_allowed_in_guild(
            interaction.user, self.bot.storage, interaction.guild.id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return

        lock = _get_sub_role_lock(interaction.guild.id, interaction.user.id)
        if lock.locked() or self.is_finished():
            try:
                await interaction.response.send_message(
                    "現在処理中またはこのパネルは終了済みだゾ。", ephemeral=True
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass
            return

        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        values = interaction.data.get("values", []) if interaction.data else []
        if not values:
            return
        raw_val = str(values[0])
        intended_action: str | None = None
        expected_cost: int | None = None
        if ":" in raw_val:
            parts = raw_val.split(":")
            if parts[0] in ("join", "leave") and len(parts) >= 2:
                intended_action = parts[0]
                raw_val = parts[1]
                if len(parts) >= 3:
                    try:
                        expected_cost = int(parts[2])
                    except (ValueError, TypeError):
                        expected_cost = None
        try:
            rid = int(raw_val)
        except (ValueError, TypeError):
            return
        async with lock:
            if self.is_finished():
                return
            member = await _fetch_fresh_member(
                interaction.guild, interaction.user, allow_fallback=False
            )
            if member is None:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "最新のロール情報を取得できなかったゾ。時間をおいて再度試してくれよな～",
                        ephemeral=True,
                    ), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            if not is_user_allowed_in_guild(
                member, self.bot.storage, interaction.guild.id
            ):
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            plans = self.bot.storage.get_sub_role_plans(interaction.guild.id)
            subs = self.bot.storage.get_user_subscriptions(
                interaction.guild.id, member.id
            )
            role = interaction.guild.get_role(rid)
            cost = plans.get(rid)
            is_currently_sub = rid in subs
            if role is None:
                if is_currently_sub:
                    self.bot.storage.unsubscribe_user_role(
                        interaction.guild.id, member.id, rid
                    )
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "そのロールは現在利用できないゾ。", ephemeral=True
                    ), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            if cost is None and not is_currently_sub:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "そのロールは現在利用できないゾ。", ephemeral=True
                    ), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            if intended_action == "join" and is_currently_sub:
                note = f"{role.mention} はすでに加入済みだゾ。"
            elif intended_action == "leave" and not is_currently_sub:
                note = f"{role.mention} はすでに解約済みだゾ。"
            elif is_currently_sub:
                # 解約（intents.members=False のスナップショットずれを防ぐため remove_roles を無条件実行）
                removed = False
                forbidden_remove = False
                try:
                    await asyncio.wait_for(
                        member.remove_roles(role, reason="ロール解約"),
                        timeout=15.0,
                    )
                    removed = True
                except discord.Forbidden:
                    forbidden_remove = True
                except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    try:
                        checked = await asyncio.wait_for(
                            interaction.guild.fetch_member(member.id),
                            timeout=15.0,
                        )
                        removed = not any(r.id == rid for r in checked.roles)
                    except Exception:
                        removed = False
                if not removed and not forbidden_remove:
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            "ロールの消去に失敗したゾ（Bot権限・順位を確認してくれよな～）。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                unsub_ok = self.bot.storage.unsubscribe_user_role(
                    interaction.guild.id, member.id, rid
                )
                if unsub_ok is False:
                    logger.warning(
                        "DBクローズによりサブスク解約の記録に失敗しました (guild=%s, user=%s, role=%s)",
                        interaction.guild.id,
                        member.id,
                        rid,
                    )
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            "ボット終了処理中のため解約状態の記録を完了できなかったゾ。再起動後に状態を確認してくれよな～",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                if forbidden_remove:
                    note = (
                        f"{role.mention} の定期課金を解約したゾ"
                        "（Bot権限・ロール順位不足のためロール自体は外せなかったため、管理者に剥奪を依頼してくれよな～）。"
                    )
                else:
                    note = f"{role.mention} の購入を解約したゾ。"
            elif expected_cost is not None and cost != expected_cost:
                note = (
                    f"{role.mention} の週額が変更されたため最新画面を更新したゾ"
                    f"（表示時: **{expected_cost:,}** → 現在: **{cost:,}** タドコイン/週）。"
                )
            else:
                # すでに買い切り購入済み・無料所持済みのロールへの二重課金を防止
                if rid in self.bot.storage.get_user_purchased_roles(
                    interaction.guild.id, member.id
                ):
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} はすでに買い切り購入済みのため、サブスク加入は不要だゾ。「🏷️ ロール付け外し」から無料で使えるゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                if any(r.id == rid for r in member.roles):
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} はすでに所持しているため、サブスク加入は不要だゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                # 権限昇格防止のため購入直前にも危険権限・Bot特権ロール重複を再検証
                guild_settings = self.bot.storage.get_guild_settings(interaction.guild.id)
                privileged_role_ids = (
                    set(guild_settings.admin_role_ids)
                    | set(guild_settings.stage_mod_role_ids)
                    | set(guild_settings.proxy_role_ids)
                )
                inspection = inspect_self_role(role, guild=interaction.guild)
                if inspection.is_blocked or role.id in privileged_role_ids:
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} は高度な権限または Bot 管理ロールに指定されているため購入できないゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                fresh_bot_member = await _fetch_fresh_bot_member(interaction.guild)
                # 非同期 REST 呼び出しの間にロール削除・プラン削除・週額変更・特権化が起きた場合に備え再検証
                role = interaction.guild.get_role(rid)
                if role is None:
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            "そのロールは現在利用できないゾ。", ephemeral=True
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                latest_plans = self.bot.storage.get_sub_role_plans(interaction.guild.id)
                latest_cost = latest_plans.get(rid)
                guild_settings = self.bot.storage.get_guild_settings(interaction.guild.id)
                privileged_role_ids = (
                    set(guild_settings.admin_role_ids)
                    | set(guild_settings.stage_mod_role_ids)
                    | set(guild_settings.proxy_role_ids)
                )
                inspection = inspect_self_role(role, guild=interaction.guild)
                if (
                    latest_cost is None
                    or latest_cost <= 0
                    or latest_cost != cost
                    or inspection.is_blocked
                    or role.id in privileged_role_ids
                ):
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} のサブスク設定または週額が更新されたため購入を中断したゾ。もう一度メニューを開き直してくれよな～",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                if (
                    fresh_bot_member is not None
                    and role >= fresh_bot_member.top_role
                ):
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} は Bot のロール順位より高いため付与できないゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                has_pending_fn = getattr(
                    self.bot.storage, "has_pending_role_purchase_escrow", None
                )
                if callable(has_pending_fn) and has_pending_fn(
                    interaction.guild.id, member.id, rid
                ):
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} の前回購入・加入処理が確認待ちだゾ。自動確認が完了するまで少し待ってくれよな～",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                # 加入（初回分をエスクロー付きで即時引き落とし）
                escrow_id = f"subbuy:{interaction.guild.id}:{member.id}:{rid}:{uuid.uuid4().hex[:12]}"
                spend_escrow_status = getattr(self.bot.storage, "try_spend_and_upsert_escrow_status", None)
                spend_escrow = getattr(self.bot.storage, "try_spend_and_upsert_escrow", None)
                use_escrow = callable(spend_escrow_status) or callable(spend_escrow)
                spend_status = "ok"
                if callable(spend_escrow_status):
                    spend_status, current = spend_escrow_status(
                        interaction.guild.id,
                        member.id,
                        cost,
                        escrow_id,
                        "sub_purchase",
                        reject_if_pending_role_id=rid,
                    )
                    ok = spend_status == "ok"
                elif callable(spend_escrow):
                    try:
                        ok, current = spend_escrow(
                            interaction.guild.id,
                            member.id,
                            cost,
                            escrow_id,
                            "sub_purchase",
                            reject_if_pending_role_id=rid,
                        )
                    except TypeError:
                        ok, current = spend_escrow(
                            interaction.guild.id, member.id, cost, escrow_id, "sub_purchase"
                        )
                    spend_status = "ok" if ok else "insufficient"
                else:
                    ok, current = self.bot.storage.try_spend_tadocoin(
                        interaction.guild.id, member.id, cost
                    )
                    spend_status = "ok" if ok else "insufficient"
                if not ok:
                    if spend_status == "pending_escrow":
                        err_msg = f"{role.mention} の前回購入・加入処理が確認待ちだゾ。自動確認が完了するまで少し待ってくれよな～"
                    elif spend_status == "closed":
                        err_msg = "ボット終了処理中のため購入を中断したゾ。"
                    elif spend_status == "overflow":
                        err_msg = "処理上限を超過したため購入できなかったゾ。"
                    else:
                        err_msg = f"タドコインが足りないゾ！（必要: **{cost:,}** / 所持: **{current:,}**）"
                    try:
                        await asyncio.wait_for(interaction.followup.send(err_msg, ephemeral=True), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                already_had_role = any(r.id == rid for r in member.roles)
                try:
                    grant_status, member = await grant_role_safely(
                        interaction.guild,
                        member,
                        role,
                        reason="ロール加入",
                        already_had_role=already_had_role,
                    )
                except asyncio.CancelledError:
                    logger.warning(
                        "サブスクロール付与処理がキャンセルされたためエスクローを保持します "
                        "(guild=%s, user=%s, role=%s, escrow_id=%s)",
                        interaction.guild.id,
                        member.id,
                        rid,
                        escrow_id,
                    )
                    raise
                except Exception:
                    logger.warning(
                        "サブスクロール付与処理中に予期しない例外が発生したため未付与確定までエスクローを保持します "
                        "(guild=%s, user=%s, role=%s, escrow_id=%s)",
                        interaction.guild.id,
                        member.id,
                        rid,
                        escrow_id,
                        exc_info=True,
                    )
                    raise
                if grant_status == "not_granted":
                    # 未付与またはロールバック成功を確認できた場合のみ返金
                    if use_escrow:
                        self.bot.storage.refund_single_game_escrow(
                            escrow_id, interaction.guild.id, member.id, cost
                        )
                    else:
                        self.bot.storage.add_tadocoin(interaction.guild.id, member.id, cost)
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            "ロールの付与に失敗したため返金したゾ（Bot権限・順位を確認してくれよな～）。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                # DBクローズ中は誤剥奪・未返金応答不整合を避け、次回起動時のエスクローリカバリへ委ねる
                if getattr(self.bot.storage, "is_closed", False):
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            "ボット終了処理中のためサブスク購入確定を中断したゾ。再起動後に自動精算されるゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                # grant_role_safely 待機中にプラン削除・特権化・ロール削除が起きた場合は即巻き戻して返金する
                post_plans = self.bot.storage.get_sub_role_plans(interaction.guild.id)
                post_settings = self.bot.storage.get_guild_settings(interaction.guild.id)
                post_priv = (
                    set(post_settings.admin_role_ids)
                    | set(post_settings.stage_mod_role_ids)
                    | set(post_settings.proxy_role_ids)
                )
                post_role = interaction.guild.get_role(rid)
                post_invalid = (
                    post_role is None
                    or rid not in post_plans
                    or rid in post_priv
                    or inspect_self_role(post_role, guild=interaction.guild).is_blocked
                )
                if post_invalid:
                    rolled_back = False
                    if already_had_role or post_role is None:
                        rolled_back = True
                    else:
                        try:
                            await asyncio.wait_for(
                                member.remove_roles(
                                    post_role, reason="サブスク加入中のプラン削除・特権化による自動巻き戻し"
                                ),
                                timeout=15.0,
                            )
                            rolled_back = True
                        except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            rolled_back = False
                    if rolled_back:
                        if use_escrow:
                            self.bot.storage.refund_single_game_escrow(
                                escrow_id, interaction.guild.id, member.id, cost
                            )
                        else:
                            self.bot.storage.add_tadocoin(interaction.guild.id, member.id, cost)
                        try:
                            await asyncio.wait_for(interaction.followup.send(
                                f"{role.mention} のサブスク設定が加入処理中に変更されたため、ロールを解除して返金したゾ。",
                                ephemeral=True,
                            ), timeout=15.0)
                        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            pass
                        return
                    # ロール解除に失敗した場合は即時返金せずエスクローを保持し、定期リカバリで解除成功後に返金する
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} の設定が加入処理中に変更されたが、ロール解除が一時失敗したため初回引き落とし分を保留しているゾ。"
                            "自動再試行でロール解除が完了し次第返金されるゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return
                if grant_status == "uncertain" and use_escrow:
                    # 通信断継続で付与成否が確認できない場合はエスクローを保持し、定期リカバリで実所持を確認して確定または返金する
                    note = (
                        f"通信エラーにより {role.mention} の付与完了を確認できなかったゾ"
                        f"（初回 **{cost:,}** タドコイン保留中）。"
                        "数分以内に自動確認され、付与済みなら契約確定・未付与なら自動返金されるゾ。"
                    )
                else:
                    next_ts = int(time.time()) + SUB_ROLE_BILLING_SECONDS
                    complete_sub = getattr(
                        self.bot.storage, "complete_sub_role_purchase", None
                    )
                    if callable(complete_sub):
                        res_sub = complete_sub(
                            interaction.guild.id,
                            member.id,
                            rid,
                            next_ts,
                            escrow_id=(escrow_id if use_escrow else None),
                            refund_amount=0,
                            price_paid=cost,
                        )
                        if res_sub is False:
                            if getattr(self.bot.storage, "is_closed", False):
                                err_text = "ボット終了処理中のため購入確定を完了できなかったゾ。再起動後に自動精算されるゾ。"
                            else:
                                if not already_had_role and post_role is not None:
                                    try:
                                        await asyncio.wait_for(
                                            member.remove_roles(
                                                post_role,
                                                reason="サブスク購入エスクロー消失による自動ロールバック",
                                            ),
                                            timeout=15.0,
                                        )
                                    except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                                        logger.warning(
                                            "エスクロー消失時のサブスクロール巻き戻しに失敗しました (guild=%s, user=%s, role=%s)",
                                            interaction.guild.id,
                                            member.id,
                                            rid,
                                        )
                                err_text = "購入処理の整合性を確認できなかったため加入を中止したゾ。もう一度試してくれよな～"
                            try:
                                await asyncio.wait_for(interaction.followup.send(err_text, ephemeral=True), timeout=15.0)
                            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                                pass
                            return
                    else:
                        self.bot.storage.subscribe_user_role(
                            interaction.guild.id, member.id, rid, next_ts
                        )
                        if use_escrow:
                            self.bot.storage.delete_game_escrow(escrow_id)
                    if grant_status == "uncertain":
                        note = (
                            f"通信エラーにより {role.mention} の付与完了を確認できなかったゾ"
                            f"（初回 **{cost:,}** タドコイン引き落とし済み・契約記録済み）。"
                            "ロールが付与されていない場合は一旦解約するか管理者へ連絡してくれよな～"
                        )
                    else:
                        note = f"{role.mention} 工事完了です...（初回 **{cost:,}** タドコイン引き落とし）"

            plans = self.bot.storage.get_sub_role_plans(interaction.guild.id)
            new_subs = self.bot.storage.get_user_subscriptions(
                interaction.guild.id, member.id
            )
            new_bal = self.bot.storage.get_tadocoin_balance(
                interaction.guild.id, member.id
            )
            next_view = SubRoleView(
                self.bot,
                interaction.guild,
                member.id,
                plans,
                new_subs,
                page=self.page,
                on_back=self.on_back,
            )
            final_embed = build_sub_role_embed(
                interaction.guild,
                plans,
                new_subs,
                new_bal,
                status_note=note,
                page=next_view.page,
            )
            self.stop()
        try:
            await asyncio.wait_for(
                interaction.edit_original_response(
                    embed=final_embed,
                    view=next_view,
                ),
                timeout=15.0,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            next_view.stop()
            try:
                await asyncio.wait_for(
                    interaction.followup.send(note, ephemeral=True),
                    timeout=15.0,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass


class TatsuMigrateConfirmView(discord.ui.View):
    """Tatsu サーバーポイント移行の確認 View（本人限定・1回限り）。"""

    def __init__(self, bot: YajuBot, guild_id: int, user_id: int) -> None:
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self._in_progress = False

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        if isinstance(error, discord.NotFound) and getattr(error, "code", None) == 10062:
            return
        logger.exception("TatsuMigrateConfirmView でエラーが発生しました。", exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "移行処理中にエラーが発生したゾ。", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "移行処理中にエラーが発生したゾ。", ephemeral=True
                )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            pass

    @discord.ui.button(
        label="✅ 移行を実行する", style=discord.ButtonStyle.success, row=0
    )
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if (
            guild is None
            or guild.id != self.guild_id
            or not isinstance(interaction.user, discord.Member)
            or interaction.user.id != self.user_id
        ):
            await interaction.response.send_message(
                "このパネルは操作できないゾ。", ephemeral=True
            )
            return

        lock = _get_tatsu_migrate_lock(guild.id, self.user_id)
        if self._in_progress or lock.locked():
            await interaction.response.send_message(
                "現在移行処理を実行中だゾ。", ephemeral=True
            )
            return

        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            return

        async with lock:
            if self.is_finished():
                return
            self._in_progress = True
            try:
                if (
                    getattr(self.bot, "_closing", False) is True
                    or getattr(self.bot, "_resetting_storage", False) is True
                    or getattr(self.bot.storage, "is_closed", False) is True
                ):
                    self.stop()
                    await interaction.edit_original_response(
                        content="ボット終了またはリセット処理中のため Tatsu ポイント移行を中断したゾ。",
                        embed=None,
                        view=None,
                    )
                    return
                if not is_user_allowed_in_guild(interaction.user, self.bot.storage, guild.id):
                    await interaction.followup.send(
                        "現在このサーバーでは一般ユーザーによる機能使用が制限されているゾ。",
                        ephemeral=True,
                    )
                    return
                settings = self.bot.storage.get_guild_settings(guild.id)
                if not settings.tatsu_migration_enabled:
                    self.stop()
                    await interaction.edit_original_response(
                        content="現在、このサーバーでは Tatsu ポイント移行の受付が停止中だゾ。",
                        embed=None,
                        view=None,
                    )
                    return
                api_key = self.bot.config.tatsu_api_key
                if not api_key:
                    self.stop()
                    await interaction.edit_original_response(
                        content="Tatsu API キーが設定されていないため移行できないゾ。",
                        embed=None,
                        view=None,
                    )
                    return

                if self.bot.storage.has_tatsu_migrated(guild.id, self.user_id):
                    self.stop()
                    await interaction.edit_original_response(
                        content="すでに Tatsu ポイント移行を実行済みだゾ（1人1回まで）。",
                        embed=None,
                        view=None,
                    )
                    return

                cur_task = asyncio.current_task()
                if cur_task is not None:
                    _ACTIVE_TATSU_MIGRATION_TASKS.add(cur_task)
                try:
                    latest_points = await fetch_tatsu_guild_points(
                        api_key, guild.id, self.user_id
                    )
                except TatsuApiError as exc:
                    if cur_task is not None:
                        _ACTIVE_TATSU_MIGRATION_TASKS.discard(cur_task)
                    await interaction.followup.send(exc.message, ephemeral=True)
                    return
                except BaseException:
                    if cur_task is not None:
                        _ACTIVE_TATSU_MIGRATION_TASKS.discard(cur_task)
                    raise
                if (
                    getattr(self.bot, "_closing", False) is True
                    or getattr(self.bot, "_resetting_storage", False) is True
                    or getattr(self.bot.storage, "is_closed", False) is True
                ):
                    if cur_task is not None:
                        _ACTIVE_TATSU_MIGRATION_TASKS.discard(cur_task)
                    await interaction.followup.send(
                        "ボット終了またはリセット処理中のため Tatsu ポイント移行を中止したゾ（ポイントは減算されていないゾ）。",
                        ephemeral=True,
                    )
                    return

                if latest_points <= 0:
                    if cur_task is not None:
                        _ACTIVE_TATSU_MIGRATION_TASKS.discard(cur_task)
                    self.stop()
                    await interaction.edit_original_response(
                        content="移行可能な Tatsu サーバーポイントが 0 pt のため中止したゾ（実行権は消費されていないゾ）。",
                        embed=None,
                        view=None,
                    )
                    return

                # 1回あたり上限（100,000pt）に収まるよう分割減算し、実減算量検証と通信断時の残高再確認を行う
                total_deducted = 0
                current_before = latest_points
                remaining = latest_points
                last_error: TatsuApiError | None = None
                uncertain_transport = False
                storage_closed = False
                max_chunks = min(500, max(50, (latest_points + TATSU_MAX_DEDUCT_PER_REQUEST - 1) // TATSU_MAX_DEDUCT_PER_REQUEST + 2))
                try:
                  for _ in range(max_chunks):
                    if remaining <= 0 or current_before <= 0:
                        break
                    if (
                        getattr(self.bot, "_closing", False) is True
                        or getattr(self.bot, "_resetting_storage", False) is True
                        or getattr(self.bot.storage, "is_closed", False) is True
                    ):
                        storage_closed = True
                        break
                    # 外部消費TOCTOU検知のため、残高2pt以上の最終チャンクは1pt残し(expected_min_after>=1)で減算してから残り1ptを減算する
                    if (
                        remaining <= TATSU_MAX_DEDUCT_PER_REQUEST
                        and current_before >= 2
                        and remaining >= current_before
                    ):
                        chunk = current_before - 1
                    else:
                        chunk = min(remaining, TATSU_MAX_DEDUCT_PER_REQUEST)
                    after_points: int | None = None
                    recovered_transport = False
                    retry_delays = (1.5, 3.0)
                    for attempt in range(len(retry_delays) + 1):
                        if (
                            getattr(self.bot, "_closing", False) is True
                            or getattr(self.bot, "_resetting_storage", False) is True
                            or getattr(self.bot.storage, "is_closed", False) is True
                        ):
                            storage_closed = True
                            break
                        try:
                            after_points = await deduct_tatsu_guild_points(
                                api_key, guild.id, self.user_id, chunk
                            )
                            break
                        except TatsuApiError as exc:
                            if exc.status_code == 429 and attempt < len(retry_delays):
                                await asyncio.sleep(retry_delays[attempt])
                                if (
                                    getattr(self.bot, "_closing", False) is True
                                    or getattr(self.bot, "_resetting_storage", False) is True
                                    or getattr(self.bot.storage, "is_closed", False) is True
                                ):
                                    storage_closed = True
                                    break
                                continue
                            last_error = exc
                            if exc.is_transport_error:
                                try:
                                    checked_points = await fetch_tatsu_guild_points(
                                        api_key, guild.id, self.user_id
                                    )
                                    expected_min_after_t = max(0, current_before - chunk)
                                    if checked_points < expected_min_after_t:
                                        uncertain_transport = True
                                        logger.error(
                                            "Tatsu ポイント移行の通信断再確認中に外部要因による残高減少を検知したため中断します "
                                            "(guild=%s, user=%s, before=%s, chunk=%s, checked=%s)",
                                            guild.id,
                                            self.user_id,
                                            current_before,
                                            chunk,
                                            checked_points,
                                        )
                                    elif expected_min_after_t > 0 and checked_points == expected_min_after_t:
                                        # 要求チャンクと完全一致しセンチネルが残存している場合のみ自動復旧を許可する
                                        total_deducted += chunk
                                        current_before = checked_points
                                        remaining = max(0, remaining - chunk)
                                        recovered_transport = True
                                    else:
                                        # 0クランプ境界・部分減少・未変化は外部消費や遅延反映と区別できないため通信不確定扱いとする
                                        uncertain_transport = True
                                except TatsuApiError:
                                    uncertain_transport = True
                                    logger.error(
                                        "Tatsu ポイント移行の減算後に通信断が継続し実減算量を確認できませんでした "
                                        "(guild=%s, user=%s, before=%s, chunk=%s, total_deducted=%s)",
                                        guild.id,
                                        self.user_id,
                                        current_before,
                                        chunk,
                                        total_deducted,
                                    )
                            break
                    if recovered_transport:
                        if current_before <= 0:
                            break
                        continue
                    if after_points is None:
                        break

                    expected_min_after = max(0, current_before - chunk)
                    if after_points < expected_min_after:
                        uncertain_transport = True
                        logger.error(
                            "Tatsu ポイント移行中に外部要因による残高減少を検知したため二重計上防止のため移行を中断しました "
                            "(guild=%s, user=%s, before=%s, chunk=%s, expected_min_after=%s, after=%s, total_deducted=%s)",
                            guild.id,
                            self.user_id,
                            current_before,
                            chunk,
                            expected_min_after,
                            after_points,
                            total_deducted,
                        )
                        break
                    actual_delta = max(0, min(chunk, current_before - after_points))
                    total_deducted += actual_delta
                    current_before = after_points
                    remaining = max(0, min(remaining - actual_delta, current_before))
                    if actual_delta == 0 or after_points <= 0:
                        break
                except BaseException:
                    if total_deducted > 0:
                        ok_abort, granted_abort, _ = self.bot.storage.try_complete_tatsu_migration(
                            guild.id,
                            self.user_id,
                            total_deducted,
                            multiplier=TATSU_MIGRATE_MULTIPLIER,
                        )
                        logger.error(
                            "Tatsu ポイント移行が途中で中断されたため減算済み分を確定記録しました "
                            "(guild=%s, user=%s, total_deducted=%s, ok=%s, granted=%s)",
                            guild.id,
                            self.user_id,
                            total_deducted,
                            ok_abort,
                            granted_abort,
                        )
                    raise
                finally:
                    if cur_task is not None:
                        _ACTIVE_TATSU_MIGRATION_TASKS.discard(cur_task)

                if total_deducted <= 0:
                    if storage_closed:
                        self.stop()
                        await interaction.edit_original_response(
                            content="ボット終了処理中のため Tatsu ポイント移行を中断したゾ（ポイントは減算されていないゾ）。",
                            embed=None,
                            view=None,
                        )
                        return
                    if uncertain_transport:
                        self.stop()
                        uncertain_text = (
                            "Tatsu API との通信エラーが継続したため、Tatsu 側でポイントが減算されたか確認できなかったゾ。"
                            "重複や消失を防ぐため、Tatsu 側の残高を確認のうえ必要なら管理者へ連絡してくれよな～"
                        )
                        try:
                            await interaction.edit_original_response(view=None)
                        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            pass
                        try:
                            await interaction.followup.send(uncertain_text, ephemeral=True)
                        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            pass
                    elif last_error is not None:
                        await interaction.followup.send(
                            last_error.message, ephemeral=True
                        )
                    else:
                        await interaction.followup.send(
                            "Tatsu 側のポイント残高が減算されなかったため移行を中止したゾ"
                            "（実行権は消費されていないゾ）。",
                            ephemeral=True,
                        )
                    return

                ok, granted, new_bal = self.bot.storage.try_complete_tatsu_migration(
                    guild.id,
                    self.user_id,
                    total_deducted,
                    multiplier=TATSU_MIGRATE_MULTIPLIER,
                )
                self.stop()
                if not ok:
                    is_closed = getattr(self.bot.storage, "is_closed", False)
                    logger.error(
                        "Tatsu ポイント減算後に移行確定記録へ失敗しました "
                        "(guild=%s, user=%s, total_deducted=%s, storage_closed=%s)",
                        guild.id,
                        self.user_id,
                        total_deducted,
                        is_closed,
                    )
                    err_msg = (
                        f"Tatsu ポイント **{total_deducted:,}** pt を減算した直後にデータ保存領域が停止したため、"
                        "タドコイン付与を記録できなかったゾ。管理者に連絡してくれよな～"
                        if is_closed
                        else "すでに移行済みのため処理を中断したゾ。"
                    )
                    try:
                        await interaction.edit_original_response(
                            content=err_msg,
                            embed=None,
                            view=None,
                        )
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                    return

                if total_deducted >= 10_000:
                    logger.warning(
                        "Tatsu 高額ポイント移行が完了しました "
                        "(guild=%s, user=%s, before_points=%s, total_deducted=%s, after_points=%s, granted=%s, new_balance=%s)",
                        guild.id,
                        self.user_id,
                        latest_points,
                        total_deducted,
                        current_before,
                        granted,
                        new_bal,
                    )
                elif current_before == 0:
                    logger.info(
                        "Tatsu ポイント全額移行が完了しました "
                        "(guild=%s, user=%s, before_points=%s, total_deducted=%s, after_points=%s, granted=%s, new_balance=%s)",
                        guild.id,
                        self.user_id,
                        latest_points,
                        total_deducted,
                        current_before,
                        granted,
                        new_bal,
                    )
                else:
                    logger.info(
                        "Tatsu ポイント移行が完了しました "
                        "(guild=%s, user=%s, before_points=%s, total_deducted=%s, after_points=%s, granted=%s, new_balance=%s)",
                        guild.id,
                        self.user_id,
                        latest_points,
                        total_deducted,
                        current_before,
                        granted,
                        new_bal,
                    )

                partial_note = ""
                if uncertain_transport:
                    partial_note = (
                        "\n⚠️ 途中のチャンクで Tatsu API との通信エラーが継続したため、未移行分の残高状態を確認できなかったゾ。"
                        "Tatsu 側の残高を確認のうえ必要なら管理者へ連絡してくれよな～"
                    )
                elif remaining > 0 and current_before > 0:
                    partial_note = (
                        f"\n⚠️ 通信エラーまたは上限により未移行残高が約 **{current_before:,}** pt 残っているゾ。"
                        "必要に応じて管理者へ連絡してくれよな～"
                    )
                done_embed = discord.Embed(
                    title="✅ Tatsu サーバーポイント移行完了",
                    description=(
                        f"Tatsu サーバーポイント **{total_deducted:,}** pt を減算し、\n"
                        f"**{granted:,}** <:tadocoin:1575197619569958942> を付与したゾ！"
                        f"{partial_note}"
                    ),
                    color=discord.Color.green(),
                )
                done_embed.add_field(
                    name="現在のタドコイン残高",
                    value=f"**{new_bal:,}** <:tadocoin:1575197619569958942>",
                    inline=False,
                )
                try:
                    await interaction.edit_original_response(
                        embed=done_embed,
                        view=None,
                    )
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
            finally:
                self._in_progress = False

    @discord.ui.button(
        label="キャンセル", style=discord.ButtonStyle.secondary, row=0
    )
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return
        lock = _get_tatsu_migrate_lock(self.guild_id, self.user_id)
        if self._in_progress or lock.locked():
            await interaction.response.send_message(
                "現在移行処理を実行中のためキャンセルできないゾ。", ephemeral=True
            )
            return
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.edit_message(
            content="Tatsu ポイント移行をキャンセルしたゾ（実行権は消費されていないゾ）。",
            embed=None,
            view=None,
        )


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(TadocoinCog(bot))
