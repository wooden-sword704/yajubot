"""ユーザーが自身のロールを付け外しできる機能（/role）とロール権限検査を提供する Cog。"""

from __future__ import annotations

import asyncio
import logging
import uuid
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.ratelimit import safe_discord_call
from yajubot.storage import GuildSettings, ProxyStorage, is_user_allowed_in_guild

logger = logging.getLogger(__name__)

_ROLE_USER_LOCKS: weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _get_role_user_lock(guild_id: int, user_id: int) -> asyncio.Lock:
    key = (guild_id, user_id)
    lock = _ROLE_USER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ROLE_USER_LOCKS[key] = lock
    return lock

HIGH_RISK_PERMISSION_LABELS: dict[str, str] = {
    "administrator": "管理者",
    "ban_members": "メンバーをBAN",
    "kick_members": "メンバーをキック",
    "moderate_members": "メンバーをタイムアウト",
    "manage_channels": "チャンネルの管理",
    "manage_guild": "サーバー管理",
    "manage_roles": "ロールの管理",
    "manage_webhooks": "ウェブフックの管理",
    "manage_messages": "メッセージの管理",
    "manage_threads": "スレッドの管理",
    "manage_nicknames": "ニックネームの管理",
    "manage_expressions": "絵文字・スタンプ等の管理",
    "create_expressions": "絵文字・スタンプ等の作成",
    "manage_events": "イベントの管理",
    "create_events": "イベントの作成",
    "mention_everyone": "@everyone・@here・全ロールへのメンション",
    "view_audit_log": "監査ログの表示",
    "view_guild_insights": "サーバーインサイトの表示",
    "view_creator_monetization_analytics": "収益化アナリティクスの表示",
    "mute_members": "メンバーをミュート",
    "deafen_members": "メンバーのスピーカーをミュート",
    "move_members": "メンバーを移動",
    "pin_messages": "メッセージのピン留め",
    "bypass_slowmode": "低速モードのバイパス",
}


@dataclass(slots=True)
class RolePermissionInspection:
    """ロール付け外し対象としての安全性検査結果。"""

    blocked_reasons: list[str] = field(default_factory=list)
    warning_permissions: list[str] = field(default_factory=list)

    @property
    def is_blocked(self) -> bool:
        return bool(self.blocked_reasons)

    @property
    def requires_confirmation(self) -> bool:
        return not self.blocked_reasons and bool(self.warning_permissions)


_HIGH_RISK_CHANNEL_OVERWRITE_PERMS: tuple[str, ...] = (
    "manage_channels",
    "manage_permissions",
    "manage_roles",
    "manage_messages",
    "manage_webhooks",
    "manage_threads",
    "manage_events",
    "create_events",
    "mention_everyone",
    "mute_members",
    "deafen_members",
    "move_members",
    "pin_messages",
    "bypass_slowmode",
)
_HIGH_RISK_CHANNEL_OVERWRITE_PERMS_SET: frozenset[str] = frozenset(
    _HIGH_RISK_CHANNEL_OVERWRITE_PERMS
)
_WARNING_CHANNEL_OVERWRITE_PERMS: tuple[str, ...] = (
    "view_channel",
    "create_instant_invite",
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
    "connect",
    "speak",
    "read_message_history",
    "attach_files",
    "embed_links",
    "priority_speaker",
    "stream",
    "request_to_speak",
    "add_reactions",
    "use_external_emojis",
    "use_external_stickers",
    "send_tts_messages",
    "send_voice_messages",
)


def _find_role_channel_overwrites(
    guild: discord.Guild, role: discord.Role
) -> tuple[list[str], list[str]]:
    """チャンネル固有の PermissionOverwrite で許可されている (高リスク権限, 警告権限) を列挙する。"""
    blocked_findings: list[str] = []
    warning_findings: list[str] = []
    channels = getattr(guild, "channels", None)
    if not channels:
        return blocked_findings, warning_findings
    for ch in channels:
        overwrites = getattr(ch, "overwrites", None)
        if not isinstance(overwrites, dict) or role not in overwrites:
            continue
        ow = overwrites[role]
        ch_name = getattr(ch, "name", str(getattr(ch, "id", "?")))
        high = [
            perm
            for perm in _HIGH_RISK_CHANNEL_OVERWRITE_PERMS
            if getattr(ow, perm, None) is True
        ]
        if high and len(blocked_findings) < 10:
            blocked_findings.append(f"#{ch_name}({','.join(high)})")
        warn: list[str] = []
        pair_fn = getattr(ow, "pair", None)
        if callable(pair_fn):
            try:
                allow_perms, _deny_perms = pair_fn()
                if getattr(allow_perms, "value", 0) != 0:
                    warn = [
                        perm
                        for perm, enabled in allow_perms
                        if enabled
                        and perm not in _HIGH_RISK_CHANNEL_OVERWRITE_PERMS_SET
                        and perm != "manage_emojis_and_stickers"
                    ]
            except Exception:
                warn = []
        if not warn:
            warn = [
                perm
                for perm in _WARNING_CHANNEL_OVERWRITE_PERMS
                if getattr(ow, perm, None) is True
            ]
        if warn and len(warning_findings) < 10:
            warning_findings.append(f"#{ch_name}({','.join(warn)})")
    return blocked_findings, warning_findings


def inspect_self_role(
    role: discord.Role, *, guild: discord.Guild | None = None
) -> RolePermissionInspection:
    """ロールが自己付け外し対象として安全か検査する。"""
    result = RolePermissionInspection()
    if role.is_default():
        result.blocked_reasons.append("@everyone ロールは設定できないゾ。")
    if role.managed:
        result.blocked_reasons.append(
            "Bot・連携等で自動管理されているロールは設定できないゾ。"
        )

    high_perms = [
        label
        for flag, label in HIGH_RISK_PERMISSION_LABELS.items()
        if getattr(role.permissions, flag, False)
    ]
    if high_perms:
        result.blocked_reasons.append(
            f"高度な権限（{', '.join(high_perms)}）が付与されているため設定できないゾ。"
        )

    if not result.blocked_reasons and role.permissions.value != 0:
        enabled = [
            perm
            for perm, is_enabled in role.permissions
            if is_enabled and perm != "manage_emojis_and_stickers"
        ]
        if enabled:
            result.warning_permissions.extend(enabled)
        else:
            result.warning_permissions.append(f"permissions={role.permissions.value}")

    if guild is not None:
        ow_blocked, ow_warnings = _find_role_channel_overwrites(guild, role)
        if ow_blocked:
            result.blocked_reasons.append(
                f"チャンネル固有の高度な上書き権限（{', '.join(ow_blocked)}）が付与されているため設定できないゾ。"
            )
        if not result.blocked_reasons and ow_warnings:
            result.warning_permissions.extend(
                f"channel_overwrite:{item}" for item in ow_warnings
            )

    return result


def _get_privileged_role_ids(settings: GuildSettings) -> set[int]:
    return (
        set(settings.admin_role_ids)
        | set(settings.stage_mod_role_ids)
        | set(settings.proxy_role_ids)
    )


async def _fetch_fresh_member(
    guild: discord.Guild,
    user: discord.abc.User,
    *,
    allow_fallback: bool = True,
) -> discord.Member | None:
    """intents.members=False 環境でも最新の所持ロールを取得するため API 優先で Member を取得する。"""
    try:
        return await asyncio.wait_for(guild.fetch_member(user.id), timeout=15.0)
    except (
        discord.NotFound,
        discord.Forbidden,
        discord.HTTPException,
        discord.RateLimited,
        aiohttp.ClientError,
        TimeoutError,
    ):
        if not allow_fallback:
            return None
        if isinstance(user, discord.Member):
            return user
        return guild.get_member(user.id)


async def _fetch_fresh_bot_member(guild: discord.Guild) -> discord.Member | None:
    """intents.members=False 環境での guild.me.top_role 陳腐化対策として Bot 自身の最新 Member を API 優先で取得する。"""
    me = guild.me
    bot_id = getattr(me, "id", None)
    if not isinstance(bot_id, int):
        return me
    try:
        return await asyncio.wait_for(guild.fetch_member(bot_id), timeout=15.0)
    except (
        discord.NotFound,
        discord.Forbidden,
        discord.HTTPException,
        discord.RateLimited,
        aiohttp.ClientError,
        TimeoutError,
    ):
        return me


async def grant_role_safely(
    guild: discord.Guild,
    member: discord.Member,
    role: discord.Role,
    *,
    reason: str,
    already_had_role: bool = False,
) -> tuple[str, discord.Member]:
    """ロールを付与し、通信断時は再確認・ロールバックまで行って結果を返す。

    戻り値 status:
      - "granted": 付与成功を確認
      - "not_granted": 未付与またはロールバック（解除）成功を確認（安全に返金可能）
      - "uncertain": 通信断継続により付与成否もロールバックも確認不能（即返金禁止）
    """
    try:
        await asyncio.wait_for(member.add_roles(role, reason=reason), timeout=15.0)
        return "granted", member
    except discord.Forbidden:
        return "not_granted", member
    except (
        discord.HTTPException,
        discord.RateLimited,
        aiohttp.ClientError,
        TimeoutError,
    ):
        pass

    # 通信断でレスポンスが欠落・遅延反映されている可能性があるため、待機後に最新状態を最大2回確認する
    for attempt in range(2):
        await asyncio.sleep(1.5 if attempt == 0 else 1.5)
        try:
            checked = await asyncio.wait_for(guild.fetch_member(member.id), timeout=15.0)
            if any(r.id == role.id for r in checked.roles):
                return "granted", checked
            if not already_had_role:
                # 遅延していた add_roles が直後に完了してタダ乗りになるのを防ぐため念のため解除を試行
                try:
                    await asyncio.wait_for(
                        checked.remove_roles(role, reason=f"{reason} 通信エラーに伴う安全ロールバック"),
                        timeout=15.0,
                    )
                except (discord.NotFound, discord.Forbidden):
                    # メンバー未所持かつロール削除済みまたはBot権限不足で付与不能のため安全に未付与確定とする
                    pass
                except (
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    return "uncertain", checked
            return "not_granted", checked
        except discord.NotFound:
            return "not_granted", member
        except (
            discord.Forbidden,
            discord.HTTPException,
            discord.RateLimited,
            aiohttp.ClientError,
            TimeoutError,
        ):
            continue

    # 元々所持していたロール（サブスク等）の場合は誤剥奪を防ぐため解除しない
    if already_had_role:
        return "granted", member

    # 状態確認もできない場合は、付与済みロールの無償残存を防ぐため解除を試行する
    try:
        await asyncio.wait_for(
            member.remove_roles(role, reason=f"{reason} 失敗に伴うロールバック"),
            timeout=15.0,
        )
        return "not_granted", member
    except (
        discord.Forbidden,
        discord.HTTPException,
        discord.RateLimited,
        aiohttp.ClientError,
        TimeoutError,
    ):
        return "uncertain", member


def resolve_user_eligible_roles(
    storage: ProxyStorage,
    guild: discord.Guild,
    member: discord.Member,
) -> tuple[list[discord.Role], set[int]]:
    """ユーザーが付け外し可能なロール一覧と現在所持ロール ID 集合を返す。

    対象は「管理者が許可したロール」かつ「ユーザーが現在所持または過去に所持していたロール」のみ。
    """
    settings = storage.get_guild_settings(guild.id)
    privileged_ids = _get_privileged_role_ids(settings)
    current_member_role_ids = {r.id for r in member.roles}
    recorded_ids = storage.get_user_toggleable_roles(guild.id, member.id)
    purchased_ids = storage.get_user_purchased_roles(guild.id, member.id)
    sub_plan_ids = set(storage.get_sub_role_plans(guild.id).keys())
    active_sub_ids = set(storage.get_user_subscriptions(guild.id, member.id).keys())

    # 買い切り購入済みロールが後からサブスクロールに変換された場合も、購入済みユーザーは付け外し可能にする
    candidate_role_ids = set(settings.self_assignable_role_ids) | (
        purchased_ids & sub_plan_ids
    )
    valid_roles: dict[int, discord.Role] = {}
    for rid in candidate_role_ids:
        if rid in privileged_ids:
            continue
        role = guild.get_role(rid)
        if role is not None and not inspect_self_role(role, guild=guild).is_blocked:
            valid_roles[rid] = role
    blocked_sub_ids = active_sub_ids - purchased_ids
    has_pending_fn = getattr(storage, "has_pending_role_purchase_escrow", None)
    pending_escrow_ids = (
        {
            rid
            for rid in valid_roles
            if has_pending_fn(guild.id, member.id, rid)
        }
        if callable(has_pending_fn)
        else set()
    )
    eligible_ids = (
        set(valid_roles.keys()) & (current_member_role_ids | recorded_ids | purchased_ids)
    ) - blocked_sub_ids - pending_escrow_ids

    eligible_roles = sorted(
        (valid_roles[rid] for rid in eligible_ids),
        key=lambda r: r.position,
        reverse=True,
    )
    return eligible_roles, current_member_role_ids


def resolve_one_time_shop_roles(
    storage: ProxyStorage,
    guild: discord.Guild,
    member: discord.Member,
) -> list[tuple[discord.Role, int, bool]]:
    """買い切り購入可能なロール一覧 (role, price, is_owned) を返す。"""
    settings = storage.get_guild_settings(guild.id)
    privileged_ids = _get_privileged_role_ids(settings)
    prices = storage.get_self_role_purchase_prices(guild.id)
    current_member_role_ids = {r.id for r in member.roles}
    recorded_ids = storage.get_user_toggleable_roles(guild.id, member.id)
    purchased_ids = storage.get_user_purchased_roles(guild.id, member.id)
    active_sub_ids = set(storage.get_user_subscriptions(guild.id, member.id).keys())
    owned_ids = (current_member_role_ids - active_sub_ids) | recorded_ids | purchased_ids

    items: list[tuple[discord.Role, int, bool]] = []
    for rid in settings.self_assignable_role_ids:
        if rid in privileged_ids:
            continue
        price = prices.get(rid, 0)
        if price <= 0:
            continue
        role = guild.get_role(rid)
        if role is None or inspect_self_role(role, guild=guild).is_blocked:
            continue
        items.append((role, price, rid in owned_ids))

    items.sort(key=lambda item: item[0].position, reverse=True)
    return items


def build_user_role_panel_embed(
    eligible_roles: list[discord.Role],
    current_role_ids: set[int],
    *,
    status_note: str | None = None,
) -> discord.Embed:
    """ユーザー向けロール付け外しパネルの Embed を生成する。"""
    embed = discord.Embed(
        title="🏷️ ロール付け外し",
        description=(
            "元々所持している対象ロールのみ、下の選択メニューから付け外しできるゾ。\n"
            "付けたいロールにチェックを入れ、外したいロールはチェックを外して送信してくれよな～"
        ),
        color=discord.Color.blurple(),
    )
    if not eligible_roles:
        embed.add_field(name="付け外し可能なロール", value="なし", inline=False)
    else:
        chunks: list[str] = []
        cur_lines: list[str] = []
        cur_len = 0
        for role in eligible_roles:
            line = f"{'✅' if role.id in current_role_ids else '⬜'} {role.mention}"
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
        max_fields = 20 if status_note else 21
        for idx, chunk in enumerate(chunks[:max_fields]):
            embed.add_field(
                name="付け外し可能なロール" if idx == 0 else "付け外し可能なロール（続き）",
                value=chunk,
                inline=False,
            )
    if status_note:
        note_val = status_note if len(status_note) <= 1024 else status_note[:1021] + "..."
        embed.add_field(name="更新結果", value=note_val, inline=False)
    return embed


class _RoleBaseView(discord.ui.View):
    """ロール操作系 View 共通のエラーハンドリングを提供する基底クラス。"""

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        if isinstance(error, discord.NotFound) and getattr(error, "code", None) == 10062:
            logger.debug("ロール操作パネルの応答期限が切れました (10062)。")
            return
        if isinstance(error, discord.RateLimited) or (
            isinstance(error, discord.HTTPException)
            and getattr(error, "status", None) == 429
        ):
            logger.warning("ロール操作パネルがレート制限されました: %s", error)
            msg = "レート制限冷えてるか～？ちょっと待ってからやり直してくれよな～頼むよ～"
        else:
            logger.exception(
                "ロール操作 View (%s) の処理中にエラーが発生しました。",
                type(self).__name__,
                exc_info=error,
            )
            msg = "ロール操作の処理中にエラーが発生したゾ。時間をおいて再度試してくれよな～"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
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


class SelfRoleToggleView(_RoleBaseView):
    """ユーザーが自身の許可済みロールを付け外しする View。"""

    MAX_SELECTS = 4
    CHUNK_SIZE = 25

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        user_id: int,
        eligible_roles: list[discord.Role],
        current_role_ids: set[int],
        *,
        on_back: Callable[[discord.Interaction], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.on_back = on_back

        displayable = eligible_roles[: self.MAX_SELECTS * self.CHUNK_SIZE]
        total_chunks = max(
            1, (len(displayable) + self.CHUNK_SIZE - 1) // self.CHUNK_SIZE
        )
        for idx in range(total_chunks):
            chunk = displayable[idx * self.CHUNK_SIZE : (idx + 1) * self.CHUNK_SIZE]
            if not chunk:
                continue
            chunk_role_ids = {role.id for role in chunk}
            options = [
                discord.SelectOption(
                    label=role.name[:100],
                    value=str(role.id),
                    default=role.id in current_role_ids,
                )
                for role in chunk
            ]
            placeholder = (
                "付け外しするロールを選択してください"
                if total_chunks == 1
                else f"付け外しするロールを選択（{idx * self.CHUNK_SIZE + 1}〜{idx * self.CHUNK_SIZE + len(chunk)}件目）"
            )
            select = discord.ui.Select(
                placeholder=placeholder,
                min_values=0,
                max_values=len(options),
                options=options,
                row=idx,
            )
            select.callback = self._make_select_callback(chunk_role_ids)
            self.add_item(select)

        if on_back is not None:
            back_btn = discord.ui.Button(
                label="◀ メニューに戻る",
                style=discord.ButtonStyle.secondary,
                row=4,
            )
            back_btn.callback = self._on_back_click
            self.add_item(back_btn)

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

    async def _on_back_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return
        lock = _get_role_user_lock(self.guild_id, self.user_id)
        if lock.locked() or self.is_finished():
            await interaction.response.defer()
            return
        async with lock:
            if self.is_finished():
                try:
                    await asyncio.wait_for(interaction.response.defer(), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            if self.on_back is not None:
                await asyncio.wait_for(self.on_back(interaction), timeout=15.0)
                if interaction.response.is_done():
                    self.stop()

    def _make_select_callback(self, chunk_role_ids: set[int]):
        async def _callback(interaction: discord.Interaction) -> None:
            await self._on_select(interaction, chunk_role_ids)

        return _callback

    async def _on_select(
        self, interaction: discord.Interaction, chunk_role_ids: set[int]
    ) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return

        try:
            await interaction.response.defer()
        except (
            discord.NotFound,
            discord.HTTPException,
            aiohttp.ClientError,
            discord.RateLimited,
            TimeoutError,
        ):
            return
        values = list(interaction.data.get("values", [])) if interaction.data else []

        async with _get_role_user_lock(guild.id, interaction.user.id):
            if self.is_finished():
                return
            if getattr(self.bot.storage, "is_closed", False):
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "ボット終了処理中のためロール操作を実行できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            member = await _fetch_fresh_member(
                guild, interaction.user, allow_fallback=False
            )
            if member is None:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "最新のロール情報を取得できなかったゾ。時間をおいて再度試してくれよな～",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            eligible_roles, current_role_ids = resolve_user_eligible_roles(
                self.bot.storage, guild, member
            )
            if not eligible_roles:
                await safe_discord_call(
                    lambda: interaction.edit_original_response(
                        content="付け外し可能なロールが現在ないゾ。",
                        embed=None,
                        view=None,
                    ),
                    context="roles.empty_edit",
                )
                self.stop()
                return

            displayed_map = {
                r.id: r for r in eligible_roles if r.id in chunk_role_ids
            }
            parsed_values: set[int] = set()
            for v in values:
                try:
                    parsed_values.add(int(v))
                except (ValueError, TypeError):
                    continue
            selected_ids = parsed_values & set(displayed_map.keys())
            currently_has = current_role_ids & set(displayed_map.keys())
            to_add = [displayed_map[rid] for rid in (selected_ids - currently_has)]
            to_remove = [displayed_map[rid] for rid in (currently_has - selected_ids)]

            added_roles: list[discord.Role] = []
            removed_roles: list[discord.Role] = []
            notes: list[str] = []
            error_msg: str | None = None

            # 途中失敗時に先行成功ロールの履歴・表示が壊れないよう1ロールずつ処理する
            try:
                for role in to_add:
                    latest_settings = self.bot.storage.get_guild_settings(guild.id)
                    latest_privileged_ids = _get_privileged_role_ids(latest_settings)
                    latest_purchased_ids = self.bot.storage.get_user_purchased_roles(
                        guild.id, member.id
                    )
                    latest_sub_plan_ids = set(
                        self.bot.storage.get_sub_role_plans(guild.id).keys()
                    )
                    latest_active_sub_ids = set(
                        self.bot.storage.get_user_subscriptions(
                            guild.id, member.id
                        ).keys()
                    )
                    latest_candidate_ids = set(
                        latest_settings.self_assignable_role_ids
                    ) | (latest_purchased_ids & latest_sub_plan_ids)
                    latest_blocked_sub_ids = (
                        latest_active_sub_ids - latest_purchased_ids
                    )
                    latest_role = guild.get_role(role.id)
                    has_pending_fn = getattr(
                        self.bot.storage, "has_pending_role_purchase_escrow", None
                    )
                    if (
                        latest_role is None
                        or role.id not in latest_candidate_ids
                        or role.id in latest_privileged_ids
                        or role.id in latest_blocked_sub_ids
                        or (callable(has_pending_fn) and has_pending_fn(guild.id, member.id, role.id))
                        or inspect_self_role(latest_role, guild=guild).is_blocked
                    ):
                        continue
                    role = latest_role
                    add_confirmed = False
                    try:
                        await asyncio.wait_for(
                            member.add_roles(role, reason="/role によるロール付与"),
                            timeout=15.0,
                        )
                        add_confirmed = True
                    except (
                        discord.HTTPException,
                        discord.RateLimited,
                        aiohttp.ClientError,
                        TimeoutError,
                    ) as exc:
                        if isinstance(exc, discord.Forbidden):
                            raise
                        # 通信断で付与が遅延反映されていた場合は履歴の残留を防ぐため待機付きで最大2回確認する
                        for chk_attempt in range(2):
                            await asyncio.sleep(1.0)
                            checked = await _fetch_fresh_member(
                                guild, member, allow_fallback=False
                            )
                            if checked is not None:
                                member = checked
                                if any(r.id == role.id for r in checked.roles):
                                    add_confirmed = True
                                    break
                                if chk_attempt == 1:
                                    break
                        if not add_confirmed:
                            # 遅延反映による履歴不整合や危険権限ロール残存を防ぐため念のため解除を試行する
                            try:
                                await asyncio.wait_for(
                                    member.remove_roles(role, reason="/role 付与通信エラーに伴う安全ロールバック"),
                                    timeout=15.0,
                                )
                            except (
                                discord.NotFound,
                                discord.Forbidden,
                                discord.HTTPException,
                                discord.RateLimited,
                                aiohttp.ClientError,
                                TimeoutError,
                            ):
                                pass
                            raise
                    # 付与通信中の設定変更・特権化・危険権限化を再検証（TOCTOU対策）
                    post_settings = self.bot.storage.get_guild_settings(guild.id)
                    post_privileged_ids = _get_privileged_role_ids(post_settings)
                    post_purchased_ids = self.bot.storage.get_user_purchased_roles(
                        guild.id, member.id
                    )
                    post_sub_plan_ids = set(
                        self.bot.storage.get_sub_role_plans(guild.id).keys()
                    )
                    post_active_sub_ids = set(
                        self.bot.storage.get_user_subscriptions(
                            guild.id, member.id
                        ).keys()
                    )
                    post_candidate_ids = set(
                        post_settings.self_assignable_role_ids
                    ) | (post_purchased_ids & post_sub_plan_ids)
                    post_blocked_sub_ids = (
                        post_active_sub_ids - post_purchased_ids
                    )
                    post_role = guild.get_role(role.id)
                    if (
                        post_role is None
                        or role.id not in post_candidate_ids
                        or role.id in post_privileged_ids
                        or role.id in post_blocked_sub_ids
                        or inspect_self_role(post_role, guild=guild).is_blocked
                    ):
                        if post_role is not None:
                            try:
                                await asyncio.wait_for(
                                    member.remove_roles(
                                        post_role,
                                        reason="/role 付与中の設定変更・特権化による自動巻き戻し",
                                    ),
                                    timeout=15.0,
                                )
                            except (
                                discord.Forbidden,
                                discord.HTTPException,
                                discord.RateLimited,
                                aiohttp.ClientError,
                                TimeoutError,
                            ):
                                logger.warning(
                                    "自己ロール付与後のTOCTOU巻き戻しに失敗しました (guild=%s, user=%s, role=%s)",
                                    guild.id,
                                    member.id,
                                    role.id,
                                )
                        continue
                    added_roles.append(post_role)
                    await asyncio.to_thread(
                        self.bot.storage.remove_user_toggleable_roles,
                        guild.id,
                        member.id,
                        [role.id],
                    )
                if added_roles:
                    notes.append("付与: " + " ".join(r.mention for r in added_roles))

                prev_recorded = (
                    self.bot.storage.get_user_toggleable_roles(guild.id, member.id)
                    if to_remove
                    else set()
                )
                for role in to_remove:
                    if getattr(self.bot.storage, "is_closed", False):
                        error_msg = "ボット終了処理中のためロール解除を中断したゾ。"
                        break
                    latest_settings = self.bot.storage.get_guild_settings(guild.id)
                    latest_privileged_ids = _get_privileged_role_ids(latest_settings)
                    latest_purchased_ids = self.bot.storage.get_user_purchased_roles(
                        guild.id, member.id
                    )
                    latest_sub_plan_ids = set(
                        self.bot.storage.get_sub_role_plans(guild.id).keys()
                    )
                    latest_active_sub_ids = set(
                        self.bot.storage.get_user_subscriptions(
                            guild.id, member.id
                        ).keys()
                    )
                    latest_candidate_ids = set(
                        latest_settings.self_assignable_role_ids
                    ) | (latest_purchased_ids & latest_sub_plan_ids)
                    latest_blocked_sub_ids = (
                        latest_active_sub_ids - latest_purchased_ids
                    )
                    latest_role = guild.get_role(role.id)
                    has_pending_fn = getattr(
                        self.bot.storage, "has_pending_role_purchase_escrow", None
                    )
                    if (
                        latest_role is None
                        or role.id not in latest_candidate_ids
                        or role.id in latest_privileged_ids
                        or role.id in latest_blocked_sub_ids
                        or (callable(has_pending_fn) and has_pending_fn(guild.id, member.id, role.id))
                        or inspect_self_role(latest_role, guild=guild).is_blocked
                    ):
                        continue
                    role = latest_role
                    # 通信断でロール解除だけ成功した場合の再付与権消失を防ぐため、1件ずつ履歴を先行記録する
                    was_recorded = role.id in prev_recorded
                    if not was_recorded:
                        recorded_ok = await asyncio.to_thread(
                            self.bot.storage.record_user_toggleable_roles,
                            guild.id,
                            member.id,
                            [role.id],
                        )
                        if not recorded_ok:
                            error_msg = "データベース終了中のためロール解除を中断したゾ。"
                            break
                    try:
                        await asyncio.wait_for(
                            member.remove_roles(role, reason="/role によるロール解除"),
                            timeout=15.0,
                        )
                    except discord.Forbidden:
                        if not was_recorded:
                            await asyncio.to_thread(
                                self.bot.storage.remove_user_toggleable_roles,
                                guild.id,
                                member.id,
                                [role.id],
                            )
                        raise
                    except (
                        discord.HTTPException,
                        discord.RateLimited,
                        aiohttp.ClientError,
                        TimeoutError,
                    ):
                        # 通信エラー時は遅延反映を考慮し待機付きで最大2回最新状態を再確認する
                        remove_confirmed = False
                        confirmed_still_present = False
                        for chk_attempt in range(2):
                            await asyncio.sleep(1.0)
                            if guild.get_role(role.id) is None:
                                break
                            checked = await _fetch_fresh_member(
                                guild, member, allow_fallback=False
                            )
                            if checked is not None:
                                member = checked
                                if not any(r.id == role.id for r in checked.roles):
                                    remove_confirmed = True
                                    break
                                confirmed_still_present = True
                        if remove_confirmed:
                            prev_recorded.add(role.id)
                            removed_roles.append(role)
                            continue
                        # ロールがまだ付与されたまま（未解除）と確定できた場合のみ先行記録を巻き戻す。
                        # 通信断継続で確認不能だった場合は、実際に解除済みだった際の所持ロール恒久消失を防ぐため履歴を残す。
                        if not was_recorded and confirmed_still_present:
                            await asyncio.to_thread(
                                self.bot.storage.remove_user_toggleable_roles,
                                guild.id,
                                member.id,
                                [role.id],
                            )
                        raise
                    prev_recorded.add(role.id)
                    removed_roles.append(role)
                if removed_roles:
                    notes.append("解除: " + " ".join(r.mention for r in removed_roles))
                if not to_add and not to_remove:
                    notes.append("変更はなかったゾ。")
            except discord.Forbidden:
                if added_roles and not any(n.startswith("付与: ") for n in notes):
                    notes.append("付与: " + " ".join(r.mention for r in added_roles))
                if removed_roles and not any(n.startswith("解除: ") for n in notes):
                    notes.append("解除: " + " ".join(r.mention for r in removed_roles))
                error_msg = "Bot の権限不足、またはロール順位が Bot より高いため変更できなかったゾ。"
            except (
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                if added_roles and not any(n.startswith("付与: ") for n in notes):
                    notes.append("付与: " + " ".join(r.mention for r in added_roles))
                if removed_roles and not any(n.startswith("解除: ") for n in notes):
                    notes.append("解除: " + " ".join(r.mention for r in removed_roles))
                error_msg = "ロールの更新中にエラーが発生したゾ。時間をおいて再度試してくれよな～"

            updated_role_ids = (
                current_role_ids - {r.id for r in removed_roles}
            ) | {r.id for r in added_roles}

            new_view = SelfRoleToggleView(
                self.bot,
                guild.id,
                member.id,
                eligible_roles,
                updated_role_ids,
                on_back=self.on_back,
            )
            try:
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=build_user_role_panel_embed(
                        eligible_roles,
                        updated_role_ids,
                        status_note="\n".join(notes) if notes else None,
                    ),
                    view=new_view,
                ), timeout=15.0)
            except (
                discord.NotFound,
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                new_view.stop()
            else:
                self.stop()

            if error_msg is not None:
                try:
                    await asyncio.wait_for(interaction.followup.send(error_msg, ephemeral=True), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    pass


ROLE_LIST_PAGE_SIZE = 10


def build_one_time_shop_embed(
    shop_items: list[tuple[discord.Role, int, bool]],
    balance: int,
    *,
    status_note: str | None = None,
    page: int = 0,
    page_size: int = ROLE_LIST_PAGE_SIZE,
) -> discord.Embed:
    """買い切りロール購入画面の Embed を生成する。"""
    embed = discord.Embed(
        title="🛒 買い切りロール購入",
        description=(
            "タドコインでロールを買い切り購入できるゾ。\n"
            "一度購入したロールは、以後「🏷️ ロール付け外し」からいつでも無料で付け外しできるゾ！"
        ),
        color=discord.Color.green(),
    )
    embed.add_field(
        name="現在の所持タドコイン",
        value=f"**{balance:,}** <:tadocoin:1575197619569958942>",
        inline=False,
    )
    total_pages = max(1, (len(shop_items) + page_size - 1) // page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    field_name = (
        f"買い切り対象ロール一覧（ページ {clamped_page + 1}/{total_pages}）"
        if total_pages > 1
        else "買い切り対象ロール一覧"
    )
    if not shop_items:
        embed.add_field(
            name=field_name,
            value="現在、購入可能な買い切りロールはないゾ。",
            inline=False,
        )
    else:
        page_items = shop_items[
            clamped_page * page_size : (clamped_page + 1) * page_size
        ]
        chunks: list[str] = []
        cur_lines: list[str] = []
        cur_len = 0
        for role, price, is_owned in page_items:
            if is_owned:
                line = f"✅ {role.mention} — 購入済み／所持済み（無料で付け外し可）"
            else:
                line = f"🛒 {role.mention} — **{price:,}** タドコイン"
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
        note_val = status_note if len(status_note) <= 1024 else status_note[:1021] + "..."
        embed.add_field(name="処理結果", value=note_val, inline=False)
    return embed


class OneTimeRoleShopView(_RoleBaseView):
    """ユーザーが買い切りロールを購入する View。"""

    PAGE_SIZE = ROLE_LIST_PAGE_SIZE

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        user_id: int,
        shop_items: list[tuple[discord.Role, int, bool]],
        *,
        page: int = 0,
        on_back: Callable[[discord.Interaction], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.on_back = on_back

        total_pages = max(1, (len(shop_items) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = max(0, min(page, total_pages - 1))
        page_items = shop_items[
            self.page * self.PAGE_SIZE : (self.page + 1) * self.PAGE_SIZE
        ]
        chunk = [
            (role, price) for role, price, is_owned in page_items if not is_owned
        ]

        if chunk:
            options = [
                discord.SelectOption(
                    label=f"購入: {role.name}"[:100],
                    description=f"価格: {price:,} タドコイン（買い切り）",
                    value=f"{role.id}:{price}",
                )
                for role, price in chunk
            ]
            select = discord.ui.Select(
                placeholder="購入する買い切りロールを選択",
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

    async def _on_back_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return
        lock = _get_role_user_lock(self.guild_id, self.user_id)
        if lock.locked() or self.is_finished():
            await interaction.response.defer()
            return
        async with lock:
            if self.is_finished():
                try:
                    await asyncio.wait_for(interaction.response.defer(), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            if self.on_back is not None:
                await asyncio.wait_for(self.on_back(interaction), timeout=15.0)
                if interaction.response.is_done():
                    self.stop()

    async def _on_prev_page(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return
        lock = _get_role_user_lock(self.guild_id, self.user_id)
        if lock.locked() or self.is_finished():
            await interaction.response.defer()
            return
        async with lock:
            if self.is_finished():
                try:
                    await asyncio.wait_for(interaction.response.defer(), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            shop_items = resolve_one_time_shop_roles(
                self.bot.storage, interaction.guild, interaction.user
            )
            balance = self.bot.storage.get_tadocoin_balance(
                interaction.guild.id, interaction.user.id
            )
            next_view = OneTimeRoleShopView(
                self.bot,
                interaction.guild.id,
                interaction.user.id,
                shop_items,
                page=self.page - 1,
                on_back=self.on_back,
            )
            try:
                await asyncio.wait_for(interaction.response.edit_message(
                    embed=build_one_time_shop_embed(shop_items, balance, page=next_view.page),
                    view=next_view,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.stop()

    async def _on_next_page(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return
        lock = _get_role_user_lock(self.guild_id, self.user_id)
        if lock.locked() or self.is_finished():
            await interaction.response.defer()
            return
        async with lock:
            if self.is_finished():
                try:
                    await asyncio.wait_for(interaction.response.defer(), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
                return
            shop_items = resolve_one_time_shop_roles(
                self.bot.storage, interaction.guild, interaction.user
            )
            balance = self.bot.storage.get_tadocoin_balance(
                interaction.guild.id, interaction.user.id
            )
            next_view = OneTimeRoleShopView(
                self.bot,
                interaction.guild.id,
                interaction.user.id,
                shop_items,
                page=self.page + 1,
                on_back=self.on_back,
            )
            try:
                await asyncio.wait_for(interaction.response.edit_message(
                    embed=build_one_time_shop_embed(shop_items, balance, page=next_view.page),
                    view=next_view,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.stop()

    async def _on_select(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return

        try:
            await interaction.response.defer()
        except (
            discord.NotFound,
            discord.HTTPException,
            aiohttp.ClientError,
            discord.RateLimited,
            TimeoutError,
        ):
            return

        raw_vals = interaction.data.get("values", []) if interaction.data else []
        if not raw_vals:
            return
        raw_val = str(raw_vals[0])
        expected_price: int | None = None
        try:
            if ":" in raw_val:
                rid_str, price_str = raw_val.split(":", 1)
                rid = int(rid_str)
                expected_price = int(price_str)
            else:
                rid = int(raw_val)
        except (ValueError, TypeError):
            return

        async with _get_role_user_lock(guild.id, interaction.user.id):
            if self.is_finished():
                return
            if getattr(self.bot.storage, "is_closed", False):
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "ボット終了処理中のため購入を実行できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            member = await _fetch_fresh_member(
                guild, interaction.user, allow_fallback=False
            )
            if member is None:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "最新のロール情報を取得できなかったゾ。時間をおいて再度試してくれよな～",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            settings = self.bot.storage.get_guild_settings(guild.id)
            privileged_ids = _get_privileged_role_ids(settings)
            prices = self.bot.storage.get_self_role_purchase_prices(guild.id)
            price = prices.get(rid, 0)
            role = guild.get_role(rid)

            if (
                role is None
                or rid not in settings.self_assignable_role_ids
                or price <= 0
            ):
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "そのロールは現在買い切り購入できないゾ。", ephemeral=True
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            if expected_price is not None and price != expected_price:
                shop_items = resolve_one_time_shop_roles(self.bot.storage, guild, member)
                new_balance = self.bot.storage.get_tadocoin_balance(guild.id, member.id)
                price_changed_msg = "価格が変更されたため最新のショップ画面を更新したゾ。"
                next_view = OneTimeRoleShopView(
                    self.bot,
                    guild.id,
                    member.id,
                    shop_items,
                    page=self.page,
                    on_back=self.on_back,
                )
                try:
                    await asyncio.wait_for(interaction.edit_original_response(
                        embed=build_one_time_shop_embed(
                            shop_items, new_balance, status_note=price_changed_msg, page=next_view.page
                        ),
                        view=next_view,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    next_view.stop()
                else:
                    self.stop()
                try:
                    await asyncio.wait_for(interaction.followup.send(price_changed_msg, ephemeral=True), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            if inspect_self_role(role, guild=guild).is_blocked or rid in privileged_ids:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{role.mention} は高度な権限または Bot 管理ロールに指定されているため購入できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            bot_member = await _fetch_fresh_bot_member(guild)
            # 非同期 REST 呼び出しの間にロール削除・設定変更・特権化・価格改定された場合に備え再検証
            role = guild.get_role(rid)
            if role is None:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "そのロールは現在利用できないゾ。", ephemeral=True
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            settings = self.bot.storage.get_guild_settings(guild.id)
            privileged_ids = _get_privileged_role_ids(settings)
            prices = self.bot.storage.get_self_role_purchase_prices(guild.id)
            price = prices.get(rid, 0)
            if (
                rid not in settings.self_assignable_role_ids
                or rid in privileged_ids
                or price <= 0
                or inspect_self_role(role, guild=guild).is_blocked
                or (expected_price is not None and price != expected_price)
            ):
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{role.mention} の販売設定または価格が更新されたため購入を中断したゾ。もう一度ショップを開き直してくれよな～",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            if bot_member is not None and role >= bot_member.top_role:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{role.mention} は Bot のロール順位より高いため付与できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            active_sub_ids = set(
                self.bot.storage.get_user_subscriptions(guild.id, member.id).keys()
            )
            owned_ids = (
                ({r.id for r in member.roles} - active_sub_ids)
                | self.bot.storage.get_user_toggleable_roles(guild.id, member.id)
                | self.bot.storage.get_user_purchased_roles(guild.id, member.id)
            )
            if rid in owned_ids:
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{role.mention} はすでに所持または購入済みだゾ。「🏷️ ロール付け外し」から無料で付け外しできるゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            has_pending_fn = getattr(
                self.bot.storage, "has_pending_role_purchase_escrow", None
            )
            if callable(has_pending_fn) and has_pending_fn(guild.id, member.id, rid):
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{role.mention} の前回購入処理が確認待ちだゾ。自動確認が完了するまで少し待ってくれよな～",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            escrow_id = f"rolebuy:{guild.id}:{member.id}:{rid}:{uuid.uuid4().hex[:12]}"
            spend_escrow_status = getattr(self.bot.storage, "try_spend_and_upsert_escrow_status", None)
            spend_escrow = getattr(self.bot.storage, "try_spend_and_upsert_escrow", None)
            use_escrow = callable(spend_escrow_status) or callable(spend_escrow)
            spend_status = "ok"
            if callable(spend_escrow_status):
                spend_status, current = spend_escrow_status(
                    guild.id,
                    member.id,
                    price,
                    escrow_id,
                    "role_purchase",
                    reject_if_pending_role_id=rid,
                )
                ok = spend_status == "ok"
            elif callable(spend_escrow):
                try:
                    ok, current = spend_escrow(
                        guild.id,
                        member.id,
                        price,
                        escrow_id,
                        "role_purchase",
                        reject_if_pending_role_id=rid,
                    )
                except TypeError:
                    ok, current = spend_escrow(
                        guild.id, member.id, price, escrow_id, "role_purchase"
                    )
                spend_status = "ok" if ok else "insufficient"
            else:
                ok, current = self.bot.storage.try_spend_tadocoin(
                    guild.id, member.id, price
                )
                spend_status = "ok" if ok else "insufficient"
            if not ok:
                if spend_status == "pending_escrow":
                    err_msg = f"{role.mention} の前回購入処理が確認待ちだゾ。自動確認が完了するまで少し待ってくれよな～"
                elif spend_status == "closed":
                    err_msg = "ボット終了処理中のため購入を中断したゾ。"
                elif spend_status == "overflow":
                    err_msg = "処理上限を超過したため購入できなかったゾ。"
                else:
                    err_msg = f"タドコインが足りないゾ！（必要: **{price:,}** / 所持: **{current:,}**）"
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        err_msg,
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            already_had_role = any(r.id == rid for r in member.roles)
            try:
                grant_status, member = await grant_role_safely(
                    guild,
                    member,
                    role,
                    reason="/role 買い切りロール購入",
                    already_had_role=already_had_role,
                )
            except asyncio.CancelledError:
                logger.warning(
                    "買い切りロール付与処理がキャンセルされたためエスクローを保持します "
                    "(guild=%s, user=%s, role=%s, escrow_id=%s)",
                    guild.id,
                    member.id,
                    rid,
                    escrow_id,
                )
                raise
            except Exception:
                logger.warning(
                    "買い切りロール付与処理中に予期しない例外が発生したため未付与確定までエスクローを保持します "
                    "(guild=%s, user=%s, role=%s, escrow_id=%s)",
                    guild.id,
                    member.id,
                    rid,
                    escrow_id,
                    exc_info=True,
                )
                raise
            if grant_status == "not_granted":
                if getattr(self.bot.storage, "is_closed", False):
                    err_refund_msg = "ロールの付与に失敗したゾ。ボット終了処理中のため、再起動後に自動返金されるゾ。"
                else:
                    if use_escrow:
                        self.bot.storage.refund_single_game_escrow(
                            escrow_id, guild.id, member.id, price
                        )
                    else:
                        self.bot.storage.add_tadocoin(guild.id, member.id, price)
                    err_refund_msg = "ロールの付与に失敗したためタドコインを返金したゾ（Bot権限・順位を確認してくれよな～）。"
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        err_refund_msg,
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            # DBクローズ中は誤剥奪・未返金応答不整合を避け、次回起動時のエスクローリカバリへ委ねる
            if getattr(self.bot.storage, "is_closed", False):
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        "ボット終了処理中のため購入確定を中断したゾ。再起動後に自動精算されるゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            # grant_role_safely 完了後に設定変更・価格停止・特権化・危険権限化が起きていないか再検証（TOCTOU対策）
            post_settings = self.bot.storage.get_guild_settings(guild.id)
            post_privileged_ids = _get_privileged_role_ids(post_settings)
            post_prices = self.bot.storage.get_self_role_purchase_prices(guild.id)
            post_role = guild.get_role(rid)
            is_dangerous = post_role is not None and (
                rid in post_privileged_ids
                or inspect_self_role(post_role, guild=guild).is_blocked
            )
            post_invalid = (
                post_role is None
                or rid not in post_settings.self_assignable_role_ids
                or post_prices.get(rid, 0) <= 0
                or is_dangerous
            )
            if post_invalid:
                rolled_back = False
                if post_role is None or (already_had_role and not is_dangerous):
                    rolled_back = True
                else:
                    try:
                        await asyncio.wait_for(
                            member.remove_roles(
                                post_role,
                                reason="/role 買い切り購入中の設定変更・特権化による自動巻き戻し",
                            ),
                            timeout=15.0,
                        )
                        rolled_back = True
                    except (
                        discord.Forbidden,
                        discord.HTTPException,
                        aiohttp.ClientError,
                        discord.RateLimited,
                        TimeoutError,
                    ) as exc:
                        logger.error(
                            "買い切りロール購入後の設定変更に伴う自動巻き戻しに失敗しました "
                            "(guild=%s, user=%s, role=%s, escrow_id=%s): %s",
                            guild.id,
                            member.id,
                            rid,
                            escrow_id,
                            exc,
                        )
                        rolled_back = False
                if rolled_back:
                    if getattr(self.bot.storage, "is_closed", False) or self.bot.is_closed():
                        try:
                            await asyncio.wait_for(
                                interaction.followup.send(
                                    f"{role.mention} の販売設定が購入処理中に変更されたためロールを解除したゾ。ボット終了処理中のため返金は再起動後に自動処理されるゾ。",
                                    ephemeral=True,
                                ),
                                timeout=15.0,
                            )
                        except (
                            discord.NotFound,
                            discord.HTTPException,
                            aiohttp.ClientError,
                            discord.RateLimited,
                            TimeoutError,
                        ):
                            pass
                        return
                    if use_escrow:
                        self.bot.storage.refund_single_game_escrow(
                            escrow_id, guild.id, member.id, price
                        )
                    else:
                        self.bot.storage.add_tadocoin(guild.id, member.id, price)
                    try:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} の販売設定が購入処理中に変更されたため、ロールを解除してタドコインを返金したゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                    except (
                        discord.NotFound,
                        discord.HTTPException,
                        aiohttp.ClientError,
                        discord.RateLimited,
                        TimeoutError,
                    ):
                        pass
                    return
                # 巻き戻し失敗かつ元々未所持だった場合はエスクローを保持し、定期リカバリによる自動解除＋返金再試行に委ねる
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{role.mention} の販売設定が購入処理中に変更されましたが、ロールの自動解除に一時失敗したため返金を保留したゾ。"
                        "自動チェックで解除・返金を再試行するゾ（解消しない場合は管理者へ連絡してくれよな～）。",
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            if grant_status == "uncertain":
                # 通信断継続で付与成否が確定できない場合は即課金確定せず、エスクローを保持して定期リカバリに精算を委ねる
                if not use_escrow:
                    completed_uncertain_ok = await asyncio.to_thread(
                        self.bot.storage.complete_one_time_role_purchase,
                        guild.id,
                        member.id,
                        rid,
                        price_paid=price,
                        unsubscribe_sub=(rid in active_sub_ids),
                        escrow_id=None,
                    )
                    if completed_uncertain_ok is False:
                        try:
                            await asyncio.wait_for(interaction.followup.send(
                                "ボット終了処理中のため購入確定を完了できなかったゾ。",
                                ephemeral=True,
                            ), timeout=15.0)
                        except (
                            discord.NotFound,
                            discord.HTTPException,
                            aiohttp.ClientError,
                            discord.RateLimited,
                            TimeoutError,
                        ):
                            pass
                        return
                uncertain_msg = (
                    f"通信エラーにより {role.mention} の付与完了を確認できなかったため、精算を保留したゾ。"
                    "自動チェックで実際の付与状態を確認し、未付与なら自動返金・付与済みなら購入確定されるゾ。"
                    if use_escrow
                    else f"通信エラーにより {role.mention} の付与完了を確認できなかったゾ。"
                    "購入履歴は記録済みなので、付与されていない場合は「🏷️ ロール付け外し」から無料で付与できるゾ。"
                )
                shop_items = resolve_one_time_shop_roles(self.bot.storage, guild, member)
                new_balance = self.bot.storage.get_tadocoin_balance(guild.id, member.id)
                next_view = OneTimeRoleShopView(
                    self.bot,
                    guild.id,
                    member.id,
                    shop_items,
                    page=self.page,
                    on_back=self.on_back,
                )
                try:
                    await asyncio.wait_for(interaction.edit_original_response(
                        embed=build_one_time_shop_embed(
                            shop_items, new_balance, status_note=uncertain_msg, page=next_view.page
                        ),
                        view=next_view,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    next_view.stop()
                else:
                    self.stop()
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        uncertain_msg,
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return

            completed_ok = await asyncio.to_thread(
                self.bot.storage.complete_one_time_role_purchase,
                guild.id,
                member.id,
                rid,
                price_paid=price,
                unsubscribe_sub=(rid in active_sub_ids),
                escrow_id=(escrow_id if use_escrow else None),
            )
            if completed_ok is False:
                if getattr(self.bot.storage, "is_closed", False):
                    err_complete_msg = "ボット終了処理中のため購入確定を完了できなかったゾ。再起動後に自動精算されるゾ。"
                else:
                    if not already_had_role and post_role is not None:
                        try:
                            await asyncio.wait_for(
                                member.remove_roles(
                                    post_role,
                                    reason="買い切り購入エスクロー消失による自動ロールバック",
                                ),
                                timeout=15.0,
                            )
                        except (
                            discord.Forbidden,
                            discord.HTTPException,
                            aiohttp.ClientError,
                            discord.RateLimited,
                            TimeoutError,
                        ):
                            logger.warning(
                                "エスクロー消失時の買い切りロール巻き戻しに失敗しました (guild=%s, user=%s, role=%s)",
                                guild.id,
                                member.id,
                                rid,
                            )
                    err_complete_msg = "購入処理の整合性を確認できなかったため購入を中止したゾ。もう一度試してくれよな～"
                try:
                    await asyncio.wait_for(interaction.followup.send(
                        err_complete_msg,
                        ephemeral=True,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    aiohttp.ClientError,
                    discord.RateLimited,
                    TimeoutError,
                ):
                    pass
                return
            note = (
                f"{role.mention} を **{price:,}** タドコインで買い切り購入したゾ！\n"
                "以後は「🏷️ ロール付け外し」から無料で付け外しできるゾ。"
            )
            shop_items = resolve_one_time_shop_roles(self.bot.storage, guild, member)
            new_balance = self.bot.storage.get_tadocoin_balance(guild.id, member.id)
            next_view = OneTimeRoleShopView(
                self.bot,
                guild.id,
                member.id,
                shop_items,
                page=self.page,
                on_back=self.on_back,
            )
            try:
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=build_one_time_shop_embed(
                        shop_items, new_balance, status_note=note, page=next_view.page
                    ),
                    view=next_view,
                ), timeout=15.0)
            except (
                discord.NotFound,
                discord.HTTPException,
                aiohttp.ClientError,
                discord.RateLimited,
                TimeoutError,
            ):
                next_view.stop()
            else:
                self.stop()


def build_role_menu_embed(
    bot: YajuBot,
    guild: discord.Guild,
    member: discord.Member,
) -> discord.Embed:
    """/role メニュー選択画面の Embed を生成する。"""
    balance = bot.storage.get_tadocoin_balance(guild.id, member.id)
    eligible_roles, _ = resolve_user_eligible_roles(bot.storage, guild, member)
    shop_items = resolve_one_time_shop_roles(bot.storage, guild, member)
    unowned_shop = sum(1 for _, _, owned in shop_items if not owned)
    plans = bot.storage.get_sub_role_plans(guild.id)
    subs = bot.storage.get_user_subscriptions(guild.id, member.id)

    embed = discord.Embed(
        title="🎭 ロールメニュー（/role）",
        description=(
            "利用したいメニューを下のボタンから選んでくれよな～\n"
            "• **🏷️ ロール付け外し**: 所持済み・買い切り済みロールを無料で付け外し\n"
            "• **🛒 買い切りロール購入**: タドコインで一度購入すると以後無料で付け外し可能\n"
            "• **👑 サブスクロール**: タドコインを毎週消費してロールを維持"
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="現在の所持タドコイン",
        value=f"**{balance:,}** <:tadocoin:1575197619569958942>",
        inline=False,
    )
    embed.add_field(
        name="利用状況",
        value=(
            f"• 付け外し可能ロール: **{len(eligible_roles)}** 件\n"
            f"• 未購入の買い切りロール: **{unowned_shop}** 件（全 {len(shop_items)} 件）\n"
            f"• サブスクロール: 加入中 **{len(subs)}** 件 / 全 **{len(plans)}** プラン"
        ),
        inline=False,
    )
    return embed


class RoleMenuView(_RoleBaseView):
    """/role のメニュー選択ハブ View。"""

    def __init__(self, bot: YajuBot, guild_id: int, user_id: int) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self._transitioning = False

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

    async def _return_to_menu(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if not is_user_allowed_in_guild(interaction.user, self.bot.storage, guild.id):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        next_view = RoleMenuView(self.bot, guild.id, interaction.user.id)
        try:
            await asyncio.wait_for(
                interaction.response.edit_message(
                    embed=build_role_menu_embed(self.bot, guild, interaction.user),
                    view=next_view,
                ),
                timeout=15.0,
            )
        except (
            discord.NotFound,
            discord.HTTPException,
            aiohttp.ClientError,
            discord.RateLimited,
            TimeoutError,
        ):
            next_view.stop()

    @discord.ui.button(
        label="🏷️ ロール付け外し", style=discord.ButtonStyle.primary, row=0
    )
    async def toggle_menu_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return

        if self.is_finished() or self._transitioning:
            await interaction.response.defer()
            return
        self._transitioning = True
        try:
            eligible_roles, current_role_ids = resolve_user_eligible_roles(
                self.bot.storage, guild, interaction.user
            )
            if not eligible_roles:
                await interaction.response.send_message(
                    "付け外しできるロールが現在ないゾ（買い切りロールを購入するか、対象ロールを所持している必要があるゾ）。",
                    ephemeral=True,
                )
                return

            next_view = SelfRoleToggleView(
                self.bot,
                guild.id,
                interaction.user.id,
                eligible_roles,
                current_role_ids,
                on_back=self._return_to_menu,
            )
            try:
                await interaction.response.edit_message(
                    embed=build_user_role_panel_embed(eligible_roles, current_role_ids),
                    view=next_view,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.stop()
        finally:
            self._transitioning = False

    @discord.ui.button(
        label="🛒 買い切りロール購入", style=discord.ButtonStyle.success, row=0
    )
    async def shop_menu_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return

        if self.is_finished() or self._transitioning:
            await interaction.response.defer()
            return
        self._transitioning = True
        try:
            shop_items = resolve_one_time_shop_roles(
                self.bot.storage, guild, interaction.user
            )
            if not shop_items:
                await interaction.response.send_message(
                    "現在、買い切り購入可能なロールが設定されていないゾ。",
                    ephemeral=True,
                )
                return

            balance = self.bot.storage.get_tadocoin_balance(guild.id, interaction.user.id)
            next_view = OneTimeRoleShopView(
                self.bot,
                guild.id,
                interaction.user.id,
                shop_items,
                on_back=self._return_to_menu,
            )
            try:
                await interaction.response.edit_message(
                    embed=build_one_time_shop_embed(shop_items, balance),
                    view=next_view,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.stop()
        finally:
            self._transitioning = False

    @discord.ui.button(
        label="👑 サブスクロール（週次）", style=discord.ButtonStyle.secondary, row=0
    )
    async def subrole_menu_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        from yajubot.cogs.tadocoin import SubRoleView, build_sub_role_embed

        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "他のユーザーのパネルは操作できないゾ。", ephemeral=True
            )
            return

        if self.is_finished() or self._transitioning:
            await interaction.response.defer()
            return
        self._transitioning = True
        try:
            plans = self.bot.storage.get_sub_role_plans(guild.id)
            if not plans:
                await interaction.response.send_message(
                    "現在、サブスクロールが設定されていないゾ。",
                    ephemeral=True,
                )
                return

            subs = self.bot.storage.get_user_subscriptions(guild.id, interaction.user.id)
            balance = self.bot.storage.get_tadocoin_balance(guild.id, interaction.user.id)
            next_view = SubRoleView(
                self.bot,
                guild,
                interaction.user.id,
                plans,
                subs,
                on_back=self._return_to_menu,
            )
            try:
                await interaction.response.edit_message(
                    embed=build_sub_role_embed(guild, plans, subs, balance),
                    view=next_view,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.stop()
        finally:
            self._transitioning = False


@app_commands.guild_only()
class RolesCog(commands.Cog):
    """ユーザー自身のロール付け外し・買い切り購入・サブスクロールコマンドを提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot

    @app_commands.command(
        name="role",
        description="ロールの付け外し・買い切り購入・サブスクロールメニューを開くゾ",
    )
    async def role_panel(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return

        await interaction.response.send_message(
            embed=build_role_menu_embed(self.bot, guild, interaction.user),
            view=RoleMenuView(self.bot, guild.id, interaction.user.id),
            ephemeral=True,
        )


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(RolesCog(bot))
