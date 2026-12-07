"""ユーザーが自身のロールを付け外しできる機能（/role）とロール権限検査を提供する Cog。"""

from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass, field

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.ratelimit import safe_discord_call
from yajubot.storage import ProxyStorage, is_user_allowed_in_guild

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
    "manage_events": "イベントの管理",
    "mention_everyone": "@everyone・@here・全ロールへのメンション",
    "view_audit_log": "監査ログの表示",
    "view_guild_insights": "サーバーインサイトの表示",
    "mute_members": "メンバーをミュート",
    "deafen_members": "メンバーのスピーカーをミュート",
    "move_members": "メンバーを移動",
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


def inspect_self_role(role: discord.Role) -> RolePermissionInspection:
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

    return result


def resolve_user_eligible_roles(
    storage: ProxyStorage,
    guild: discord.Guild,
    member: discord.Member,
) -> tuple[list[discord.Role], set[int]]:
    """ユーザーが付け外し可能なロール一覧と現在所持ロール ID 集合を返す。

    対象は「管理者が許可したロール」かつ「ユーザーが現在所持または過去に所持していたロール」のみ。
    """
    settings = storage.get_guild_settings(guild.id)
    privileged_role_ids = (
        set(settings.admin_role_ids)
        | set(settings.stage_mod_role_ids)
        | set(settings.proxy_role_ids)
    )
    valid_roles: dict[int, discord.Role] = {}
    for rid in settings.self_assignable_role_ids:
        if rid in privileged_role_ids:
            continue
        role = guild.get_role(rid)
        if role is not None and not inspect_self_role(role).is_blocked:
            valid_roles[rid] = role

    current_member_role_ids = {r.id for r in member.roles}
    recorded_ids = storage.get_user_toggleable_roles(guild.id, member.id)
    eligible_ids = set(valid_roles.keys()) & (current_member_role_ids | recorded_ids)

    eligible_roles = sorted(
        (valid_roles[rid] for rid in eligible_ids),
        key=lambda r: r.position,
        reverse=True,
    )
    return eligible_roles, current_member_role_ids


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
    lines: list[str] = []
    used_len = 0
    for role in eligible_roles:
        line = f"{'✅' if role.id in current_role_ids else '⬜'} {role.mention}"
        next_len = used_len + len(line) + (1 if lines else 0)
        if next_len > 950:
            break
        lines.append(line)
        used_len = next_len
    if lines and len(lines) < len(eligible_roles):
        lines.append(f"ほか {len(eligible_roles) - len(lines)} 件")
    embed.add_field(
        name="付け外し可能なロール",
        value="\n".join(lines) if lines else "なし",
        inline=False,
    )
    if status_note:
        note_val = status_note if len(status_note) <= 1024 else status_note[:1021] + "..."
        embed.add_field(name="更新結果", value=note_val, inline=False)
    return embed


class SelfRoleToggleView(discord.ui.View):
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
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id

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

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        if isinstance(error, discord.NotFound) and getattr(error, "code", None) == 10062:
            return
        logger.exception("SelfRoleToggleView でエラーが発生しました。", exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "ロールの更新中にエラーが発生したゾ。", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "ロールの更新中にエラーが発生したゾ。", ephemeral=True
                )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited):
            pass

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
        if not is_user_allowed_in_guild(interaction.user, self.bot.storage, guild.id):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        values = list(interaction.data.get("values", [])) if interaction.data else []

        async with _get_role_user_lock(guild.id, interaction.user.id):
            # 異クライアント同時操作時にロック待ちで古いスナップショットを使わないよう最新メンバーを取得
            member: discord.Member = interaction.user
            if hasattr(guild, "fetch_member"):
                try:
                    fetched = await guild.fetch_member(interaction.user.id)
                    if isinstance(fetched, discord.Member):
                        member = fetched
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                    TypeError,
                ):
                    pass
            eligible_roles, current_role_ids = resolve_user_eligible_roles(
                self.bot.storage, guild, member
            )
            if not eligible_roles:
                self.stop()
                await safe_discord_call(
                    lambda: interaction.edit_original_response(
                        content="付け外し可能なロールが現在ないゾ。",
                        embed=None,
                        view=None,
                    ),
                    context="roles.empty_edit",
                )
                return

            displayed_map = {
                r.id: r for r in eligible_roles if r.id in chunk_role_ids
            }
            selected_ids = {int(v) for v in values} & set(displayed_map.keys())
            currently_has = current_role_ids & set(displayed_map.keys())
            to_add = [displayed_map[rid] for rid in (selected_ids - currently_has)]
            to_remove = [displayed_map[rid] for rid in (currently_has - selected_ids)]

            added_roles: list[discord.Role] = []
            removed_roles: list[discord.Role] = []
            notes: list[str] = []
            error_msg: str | None = None

            try:
                if to_add:
                    await member.add_roles(*to_add, reason="/role によるロール付与")
                    added_roles = to_add
                    await asyncio.to_thread(
                        self.bot.storage.remove_user_toggleable_roles,
                        guild.id,
                        member.id,
                        [r.id for r in added_roles],
                    )
                    notes.append("付与: " + " ".join(r.mention for r in added_roles))
                if to_remove:
                    # 通信断による永久喪失を防ぐため、解除前に履歴を先行記録し確定失敗(Forbidden)時のみ戻す
                    remove_ids = [r.id for r in to_remove]
                    await asyncio.to_thread(
                        self.bot.storage.record_user_toggleable_roles,
                        guild.id,
                        member.id,
                        remove_ids,
                    )
                    try:
                        await member.remove_roles(*to_remove, reason="/role によるロール解除")
                    except discord.Forbidden:
                        await asyncio.to_thread(
                            self.bot.storage.remove_user_toggleable_roles,
                            guild.id,
                            member.id,
                            remove_ids,
                        )
                        raise
                    removed_roles = to_remove
                    notes.append("解除: " + " ".join(r.mention for r in removed_roles))
                if not to_add and not to_remove:
                    notes.append("変更はなかったゾ。")
            except discord.Forbidden:
                error_msg = "Bot の権限不足、またはロール順位が Bot より高いため変更できなかったゾ。"
            except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                error_msg = "ロールの更新中にエラーが発生したゾ。時間をおいて再度試してくれよな～"

            updated_role_ids = (
                current_role_ids - {r.id for r in removed_roles}
            ) | {r.id for r in added_roles}

            self.stop()
            new_view = SelfRoleToggleView(
                self.bot,
                guild.id,
                member.id,
                eligible_roles,
                updated_role_ids,
            )
            try:
                await interaction.edit_original_response(
                    embed=build_user_role_panel_embed(
                        eligible_roles,
                        updated_role_ids,
                        status_note="\n".join(notes) if notes else None,
                    ),
                    view=new_view,
                )
            except discord.HTTPException:
                pass

            if error_msg is not None:
                try:
                    await interaction.followup.send(error_msg, ephemeral=True)
                except discord.HTTPException:
                    pass


@app_commands.guild_only()
class RolesCog(commands.Cog):
    """ユーザー自身のロール付け外しコマンドを提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot

    @app_commands.command(
        name="role",
        description="元々持っている対象ロールを自分で付け外しするゾ",
    )
    async def role_panel(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return

        settings = self.bot.storage.get_guild_settings(guild.id)
        if not settings.self_assignable_role_ids:
            await interaction.response.send_message(
                "変更できるロールが設定されていない、または設定されたロールはすべて持っていないゾ。",
                ephemeral=True,
            )
            return

        eligible_roles, current_role_ids = resolve_user_eligible_roles(
            self.bot.storage, guild, interaction.user
        )
        if not eligible_roles:
            await interaction.response.send_message(
                "変更できるロールが設定されていない、または設定されたロールはすべて持っていないゾ。",
                ephemeral=True,
            )
            return

        view = SelfRoleToggleView(
            self.bot,
            guild.id,
            interaction.user.id,
            eligible_roles,
            current_role_ids,
        )
        await interaction.response.send_message(
            embed=build_user_role_panel_embed(eligible_roles, current_role_ids),
            view=view,
            ephemeral=True,
        )


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(RolesCog(bot))
