"""管理者設定（ロール制限）・送信者照会・暗号化削除ログ閲覧を提供する Cog。"""

from __future__ import annotations

import asyncio
import logging
import re
import weakref

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.cogs.proxy import can_manage_bot
from yajubot.cogs.roles import (
    _fetch_fresh_bot_member,
    _get_role_user_lock,
    inspect_self_role,
)

_ADMIN_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()
from yajubot.storage import (
    BumpNotifySettings,
    GuildSettings,
    OWNER_USER_ID,
    ProxyEditRecord,
    ProxyMessageRecord,
    get_owner_user_id,
)

logger = logging.getLogger(__name__)
_ADMIN_GUILD_LOCKS: weakref.WeakValueDictionary[int, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _get_admin_guild_lock(guild_id: int) -> asyncio.Lock:
    lock = _ADMIN_GUILD_LOCKS.get(guild_id)
    if lock is None:
        lock = asyncio.Lock()
        _ADMIN_GUILD_LOCKS[guild_id] = lock
    return lock

MESSAGE_LINK_OR_ID_PATTERN = re.compile(
    r"^(?:https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/channels/\d+/\d+/)?(?P<id>\d+)/?$"
)
LOGS_PER_PAGE = 5


def parse_message_id(raw: str) -> int | None:
    """メッセージ ID または Discord メッセージリンクからメッセージ ID を抽出する。"""
    if not raw:
        return None
    m = MESSAGE_LINK_OR_ID_PATTERN.match(raw.strip())
    if not m:
        return None
    val = int(m.group("id"))
    if val <= 0 or val > (1 << 63) - 1:
        return None
    return val


ROLE_SETTING_CONFIG: dict[str, dict[str, str]] = {
    "proxy": {
        "attr": "proxy_role_ids",
        "field_name": "発信・返信 許可ロール",
        "empty_text": "未設定（管理者・管理ロールのみ利用可）",
        "title": "🔐 発信・返信 許可ロール設定",
        "description": (
            "身代わり送信・返信（`/proxy`・`/say`・返信ボタン）を利用できるロールを設定するゾ。\n"
            "下の選択メニューから許可したいロールを選んでくれよな～"
        ),
        "placeholder": "発信・返信を許可するロールを選択",
    },
    "admin": {
        "attr": "admin_role_ids",
        "field_name": "Bot管理（/admin・/proxy）許可ロール",
        "empty_text": "未設定（サーバー管理者のみ利用可）",
        "title": "🛡️ Bot管理（/admin・/proxy）許可ロール設定",
        "description": (
            "管理パネル（`/admin panel`）や代理送信管理などの Bot 管理機能を利用できるロールを設定するゾ。\n"
            "下の選択メニューから許可したいロールを選んでくれよな～"
        ),
        "placeholder": "Bot管理(/admin・/proxy)を許可するロールを選択",
    },
    "stage_mod": {
        "attr": "stage_mod_role_ids",
        "field_name": "ステージモデレーターロール",
        "empty_text": "未設定（Bot管理者のみ承認・拒否可能）",
        "title": "🎙️ ステージモデレーターロール設定",
        "description": (
            "ステージチャンネルのスピーカーリクエストを承認・拒否できるモデレーターロールを設定するゾ。\n"
            "下の選択メニューから許可したいロールを選んでくれよな～"
        ),
        "placeholder": "ステージモデレーターロールを選択",
    },
}


def _format_id_mentions(
    ids: list[int] | tuple[int, ...], kind: str, empty_text: str
) -> str:
    if not ids:
        return empty_text

    mentions: list[str] = []
    used_length = 0
    for item_id in ids:
        mention = f"<@&{item_id}>" if kind == "role" else f"<#{item_id}>"
        next_length = used_length + len(mention) + (2 if mentions else 0)
        if next_length > 850:
            break
        mentions.append(mention)
        used_length = next_length

    remaining = len(ids) - len(mentions)
    value = ", ".join(mentions)
    if remaining:
        value += f"\nほか {remaining} 件"
    return value


def _format_roles(role_ids: list[int] | tuple[int, ...], empty_text: str) -> str:
    return _format_id_mentions(role_ids, "role", empty_text)


def _format_log_channel(channel_id: int | None) -> str:
    return (
        f"<#{channel_id}> (`{channel_id}`)"
        if channel_id is not None
        else "未設定（編集・削除ログのチャンネル通知は無効）"
    )


def build_settings_embed(settings: GuildSettings) -> discord.Embed:
    """現在のギルド権限設定をまとめた Embed を生成する。"""
    embed = discord.Embed(
        title="yajubot 管理設定パネル",
        description="ロール権限・ログチャンネルの設定、および暗号化ログからの送信者照会・削除ログ閲覧が行えるゾ",
        color=discord.Color.gold(),
    )
    for cfg in ROLE_SETTING_CONFIG.values():
        role_ids = getattr(settings, cfg["attr"])
        embed.add_field(
            name=cfg["field_name"],
            value=_format_roles(role_ids, cfg["empty_text"]),
            inline=False,
        )
    embed.add_field(
        name="編集・削除ログチャンネル",
        value=_format_log_channel(settings.log_channel_id),
        inline=False,
    )
    embed.add_field(
        name="付け外し可能ロール（/role）",
        value=_format_roles(
            list(settings.self_assignable_role_ids),
            "未設定（ユーザーによるロール付け外しは無効）",
        ),
        inline=False,
    )
    excluded_empty = (
        "未設定（反転モード有効のため全チャンネルで獲得無効）"
        if settings.tadocoin_excluded_channels_inverted
        else "未設定（全チャンネルでチャット獲得有効）"
    )
    excluded_text = _format_id_mentions(
        settings.tadocoin_excluded_channel_ids,
        "channel",
        excluded_empty,
    )
    if settings.tadocoin_excluded_channels_inverted and settings.tadocoin_excluded_channel_ids:
        excluded_text = f"🔁 反転モード（選択のみ獲得可）\n{excluded_text}"
    embed.add_field(
        name="タドコイン獲得例外チャンネル",
        value=excluded_text[:1024],
        inline=False,
    )
    fun_ch_empty = "未設定（全チャンネルで使用可能）"
    fun_ch_text = _format_id_mentions(
        settings.fun_command_channel_ids,
        "channel",
        fun_ch_empty,
    )
    if settings.fun_command_channel_ids:
        fun_mode_prefix = (
            "🔁 禁止モード（選択チャンネルで使用禁止）"
            if settings.fun_command_channels_inverted
            else "✅ 許可モード（選択チャンネルのみ使用可）"
        )
        fun_ch_text = f"{fun_mode_prefix}\n{fun_ch_text}"
    embed.add_field(
        name="コマンド使用チャンネル制限（代理送信以外）",
        value=fun_ch_text[:1024],
        inline=False,
    )
    general_state = (
        "🟢 許可（通常運用）"
        if settings.allow_general_users
        else "🔴 拒否（管理者のみ使用可能）"
    )
    embed.add_field(
        name="一般ユーザーの使用",
        value=general_state,
        inline=False,
    )
    tatsu_state = (
        "🟢 受付中（/tatsu_migrate 有効）"
        if settings.tatsu_migration_enabled
        else "🔴 停止中（/tatsu_migrate 無効）"
    )
    embed.add_field(
        name="Tatsu ポイント移行受付",
        value=tatsu_state,
        inline=False,
    )
    return embed


def build_role_setting_embed(settings: GuildSettings, mode: str) -> discord.Embed:
    """各ロール設定画面用の説明付き Embed を生成する。"""
    cfg = ROLE_SETTING_CONFIG[mode]
    role_ids = getattr(settings, cfg["attr"])
    embed = discord.Embed(
        title=cfg["title"],
        description=cfg["description"],
        color=discord.Color.gold(),
    )
    embed.add_field(
        name=f"現在の設定（{cfg['field_name']}）",
        value=_format_roles(role_ids, cfg["empty_text"]),
        inline=False,
    )
    return embed


def build_log_channel_setting_embed(settings: GuildSettings) -> discord.Embed:
    """編集・削除ログチャンネル設定画面用の説明付き Embed を生成する。"""
    embed = discord.Embed(
        title="📝 編集・削除ログチャンネル設定",
        description=(
            "プロキシメッセージが編集・削除された際に通知を送るチャンネルを設定するゾ。\n"
            "下の選択メニューから送信先のテキストチャンネルまたはスレッドを選んでくれよな～"
        ),
        color=discord.Color.gold(),
    )
    embed.add_field(
        name="現在の設定（編集・削除ログチャンネル）",
        value=_format_log_channel(settings.log_channel_id),
        inline=False,
    )
    return embed


ROLE_LIST_PAGE_SIZE = 10


def _append_paginated_field(
    embed: discord.Embed,
    field_name: str,
    lines: list[str],
    empty_text: str,
    *,
    page: int = 0,
    page_size: int = ROLE_LIST_PAGE_SIZE,
    max_field_len: int = 950,
) -> tuple[int, int]:
    """行リストをページ分割し、文字数上限を超えないよう安全に Embed フィールドへ追加する。"""
    total_items = len(lines)
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    clamped_page = max(0, min(page, total_pages - 1))
    display_name = (
        f"{field_name}（ページ {clamped_page + 1}/{total_pages}）"
        if total_pages > 1
        else field_name
    )
    if not lines:
        embed.add_field(name=display_name, value=empty_text, inline=False)
        return clamped_page, total_pages
    page_lines = lines[clamped_page * page_size : (clamped_page + 1) * page_size]
    chunks: list[str] = []
    cur_lines: list[str] = []
    cur_len = 0
    for line in page_lines:
        safe_line = line if len(line) <= 1020 else line[:1017] + "..."
        add_len = len(safe_line) + (1 if cur_lines else 0)
        if cur_lines and cur_len + add_len > max_field_len:
            chunks.append("\n".join(cur_lines))
            cur_lines = [safe_line]
            cur_len = len(safe_line)
        else:
            cur_lines.append(safe_line)
            cur_len += add_len
    if cur_lines:
        chunks.append("\n".join(cur_lines))
    for idx, chunk in enumerate(chunks):
        embed.add_field(
            name=display_name if idx == 0 else f"{display_name}（続き）",
            value=chunk,
            inline=False,
        )
    return clamped_page, total_pages


def build_self_role_setting_embed(
    settings: GuildSettings,
    purchase_prices: dict[int, int] | None = None,
    *,
    page: int = 0,
    page_size: int = ROLE_LIST_PAGE_SIZE,
) -> discord.Embed:
    """ロール付け外し設定画面用の説明付き Embed を生成する。"""
    embed = discord.Embed(
        title="🏷️ ロール付け外し設定（/role）",
        description=(
            "ユーザーが `/role` で付け外し・買い切り購入できるロールを設定するゾ。\n"
            "選択メニューは25件ずつ追加・削除できます。全件解除ボタンで設定を空にできます。\n"
            "「💰 買い切り価格設定」から、非所持ユーザーにタドコインで購入させるか（0で非所持時は購入不可）を設定できるゾ。\n"
            "※ 権限付きロールは警告が表示され、高度な権限（管理者・BAN・キック・TO・チャンネル/サーバー管理等）を持つロールは設定できないゾ。"
        ),
        color=discord.Color.gold(),
    )
    prices = purchase_prices or {}
    lines: list[str] = []
    for rid in settings.self_assignable_role_ids:
        price = prices.get(rid, 0)
        if price > 0:
            lines.append(
                f"• <@&{rid}> — 買い切り可: **{price:,}** <:tadocoin:1575197619569958942>"
            )
        else:
            lines.append(f"• <@&{rid}> — 非所持時は購入不可（所持者のみ）")
    _append_paginated_field(
        embed,
        "現在の設定（付け外し可能ロール）",
        lines,
        "未設定（ユーザーによるロール付け外しは無効）",
        page=page,
        page_size=page_size,
    )
    return embed


def build_self_role_warning_embed(
    warning_roles: list[tuple[discord.Role, list[str]]],
) -> discord.Embed:
    """権限付きロールを設定しようとした際の確認警告 Embed を生成する。"""
    embed = discord.Embed(
        title="⚠️ 権限付きロールが含まれています",
        description=(
            "選択されたロールにコスメロール以外の権限が付与されているゾ。\n"
            "誤って重要なロールを付け外し対象にしないよう確認してくれよな～\n"
            "このまま設定を反映する場合は「続行して設定を反映」を押してくれゾ。"
        ),
        color=discord.Color.orange(),
    )
    total_chars = len(embed.title or "") + len(embed.description or "")
    for idx, (role, perms) in enumerate(warning_roles[:10]):
        perm_text = ", ".join(perms[:10])
        if len(perms) > 10:
            perm_text += f" ほか {len(perms) - 10} 件"
        if len(perm_text) > 450:
            perm_text = perm_text[:447] + "..."
        field_name = f"ロール: {role.name}"[:256]
        field_value = f"{role.mention}\n付与権限: `{perm_text}`"[:1024]
        if total_chars + len(field_name) + len(field_value) > 5400:
            remaining = len(warning_roles) - idx
            embed.add_field(
                name="その他",
                value=f"ほか {remaining} 件の権限付きロールが含まれています。",
                inline=False,
            )
            break
        embed.add_field(name=field_name, value=field_value, inline=False)
        total_chars += len(field_name) + len(field_value)
    return embed


def _merge_selected_ids(
    current_ids: list[int] | tuple[int, ...],
    selected_ids: list[int],
    *,
    remove: bool,
) -> list[int]:
    selected = set(selected_ids)
    if remove:
        return [item_id for item_id in current_ids if item_id not in selected]
    return list(dict.fromkeys([*current_ids, *selected_ids]))


def _can_manage_admin_roles(guild: discord.Guild, user: discord.abc.User) -> bool:
    """Bot 管理ロール（admin_role_ids）の変更権限（オーナーまたはサーバー管理者）を検証する。"""
    if getattr(user, "id", None) == get_owner_user_id() or getattr(user, "id", None) == guild.owner_id:
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(perms is not None and getattr(perms, "administrator", False))


def _can_manage_discord_roles(guild: discord.Guild, user: discord.abc.User) -> bool:
    """ロール付与対象・販売設定の変更権限（オーナー・管理者・ロールの管理）を検証する。"""
    if _can_manage_admin_roles(guild, user):
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(perms is not None and getattr(perms, "manage_roles", False))


def _check_role_hierarchy(
    guild: discord.Guild,
    user: discord.abc.User,
    role: discord.Role,
    *,
    check_bot_hierarchy: bool = True,
    bot_member: discord.Member | None = None,
) -> str | None:
    """Bot および実行者のロール順位上、対象ロールを設定・操作可能か検証する。"""
    effective_bot = bot_member if bot_member is not None else guild.me
    if check_bot_hierarchy:
        if effective_bot is None:
            return "Bot のロール情報を取得できなかったため安全のため操作を中断したゾ。"
        if role >= effective_bot.top_role:
            return f"{role.mention} は Bot の最上位ロール以上の順位のため操作できないゾ。"
    if getattr(user, "id", None) == get_owner_user_id() or getattr(user, "id", None) == guild.owner_id:
        return None
    if not isinstance(user, discord.Member):
        return "実行者のロール情報を取得できなかったため安全のため設定を中断したゾ。"
    if role >= user.top_role:
        return f"{role.mention} は実行者の最上位ロール以上の順位のため設定できないゾ。"
    return None


def build_tadocoin_excluded_embed(settings: GuildSettings) -> discord.Embed:
    """タドコイン獲得例外チャンネル設定画面用の Embed を生成する。"""
    excluded_empty = (
        "未設定（反転モード有効のため全チャンネルで獲得無効）"
        if settings.tadocoin_excluded_channels_inverted
        else "未設定（全チャンネルでチャット獲得有効）"
    )
    excluded_text = _format_id_mentions(
        settings.tadocoin_excluded_channel_ids,
        "channel",
        excluded_empty,
    )
    embed = discord.Embed(
        title="<:tadocoin:1575197619569958942> タドコイン獲得例外チャンネル設定",
        description=(
            "発言してもタドコインが増えない例外チャンネルを設定するゾ。\n"
                "選択メニューは25件ずつ追加・削除できます。全件解除ボタンで設定を空にできます。"
        ),
        color=discord.Color.gold(),
    )
    mode_label = (
        "ON（選択チャンネル**のみ**獲得可能）"
        if settings.tadocoin_excluded_channels_inverted
        else "OFF（選択チャンネルを除外）"
    )
    embed.add_field(name="現在の例外チャンネル", value=excluded_text, inline=False)
    embed.add_field(name="反転モード", value=mode_label, inline=False)
    return embed


def build_fun_command_channels_embed(settings: GuildSettings) -> discord.Embed:
    """コマンド使用チャンネル制限（代理送信以外）設定画面用の Embed を生成する。"""
    channels_text = _format_id_mentions(
        settings.fun_command_channel_ids,
        "channel",
        "未設定（全チャンネルで使用可能）",
    )
    embed = discord.Embed(
        title="🚫 コマンド使用チャンネル制限（代理送信以外）",
        description=(
            "おみくじ・チンポコダンス・イキスギ・各種ゲーム・翻訳など、\n"
            "チャンネルに公開投稿するコマンドの使用チャンネルを制限するゾ。\n"
            "※ 代理送信・ルーレット・`/speaker_request`・`/admin` および\n"
            "　`/role`・`/help`・`/tatsu_migrate`（エフェメラル系）は対象外だゾ。\n"
            "選択メニューは25件ずつ追加・削除できます。カテゴリを選ぶと配下の全チャンネルに適用されるゾ。\n"
            "全件解除ボタンで制限を解除（全チャンネル使用可能）できます。"
        ),
        color=discord.Color.gold(),
    )
    mode_label = (
        "ON（選択チャンネルで**使用禁止**）"
        if settings.fun_command_channels_inverted
        else "OFF（選択チャンネル**のみ**使用可能）"
    )
    embed.add_field(name="現在の対象チャンネル", value=channels_text, inline=False)
    embed.add_field(name="反転モード", value=mode_label, inline=False)
    return embed


def build_tadocoin_override_embed(
    *,
    last_updated: tuple[int, int] | None = None,
) -> discord.Embed:
    """ユーザータドコイン上書き設定画面用の Embed を生成する。"""
    embed = discord.Embed(
        title="💰 ユーザータドコイン上書き設定",
        description=(
            "指定ユーザーのタドコイン所持数を任意の数に上書きするゾ。\n"
            "下の選択メニューから対象ユーザーを選ぶと、所持数入力モーダルが開くゾ。"
        ),
        color=discord.Color.gold(),
    )
    if last_updated is not None:
        uid, amount = last_updated
        embed.add_field(
            name="直近の上書き結果",
            value=f"<@{uid}> のタドコインを **{amount:,}** に設定したゾ。",
            inline=False,
        )
    return embed


def build_sub_role_plan_embed(
    bot: YajuBot,
    guild_id: int,
    *,
    page: int = 0,
    page_size: int = ROLE_LIST_PAGE_SIZE,
) -> discord.Embed:
    """サブスクロール設定画面用の Embed を生成する。"""
    plans = bot.storage.get_sub_role_plans(guild_id)
    embed = discord.Embed(
        title="👑 サブスクロール設定（/role）",
        description=(
            "ユーザーが週額タドコインで維持できるサブスクロールを設定するゾ。\n"
            "下の選択メニューからロールを選ぶと、毎週の引き落とし額入力モーダルが開くゾ（0 を入力するとプラン解除）。"
        ),
        color=discord.Color.gold(),
    )
    lines = [
        f"• <@&{rid}> — **{cost:,}** <:tadocoin:1575197619569958942>/週"
        for rid, cost in plans.items()
    ]
    _append_paginated_field(
        embed,
        "現在のプラン一覧",
        lines,
        "未設定",
        page=page,
        page_size=page_size,
    )
    return embed


def build_lookup_embed(
    record: ProxyMessageRecord,
    edit_history: list[ProxyEditRecord] | None = None,
) -> discord.Embed:
    """メッセージ照会結果の Embed を生成する。"""
    status_text = f"🗑️ 削除済み（{record.deleted_at or '日時不明'}）" if record.is_deleted else "✅ 存在中"
    embed = discord.Embed(
        title="送信者・メッセージログ照会結果",
        color=discord.Color.red() if record.is_deleted else discord.Color.green(),
    )
    embed.add_field(name="送信者", value=f"<@{record.author_id}> (`{record.author_id}`)", inline=True)
    embed.add_field(name="状態", value=status_text, inline=True)
    embed.add_field(name="チャンネル", value=f"<#{record.channel_id}> (`{record.channel_id}`)", inline=True)
    embed.add_field(name="送信日時", value=record.created_at, inline=True)
    if record.edited_at:
        embed.add_field(name="最終編集", value=record.edited_at, inline=True)
    if record.reply_target_id:
        embed.add_field(name="返信先メッセージ ID", value=f"`{record.reply_target_id}`", inline=True)

    snippet = record.content if len(record.content) <= 1000 else record.content[:997] + "..."
    embed.add_field(
        name="記録された内容（最新・復号済み）",
        value=snippet if snippet else "(空)",
        inline=False,
    )

    if edit_history:
        history_lines: list[str] = []
        for idx, hist in enumerate(edit_history[:5], start=1):
            old_s = " ".join(hist.old_content.split())
            new_s = " ".join(hist.new_content.split())
            if len(old_s) > 80:
                old_s = old_s[:77] + "..."
            if len(new_s) > 80:
                new_s = new_s[:77] + "..."
            history_lines.append(
                f"**{idx}. [{hist.edited_at}]**\n前: {old_s or '(空)'}\n後: {new_s or '(空)'}"
            )
        history_value = "\n".join(history_lines)
        if len(history_value) > 1024:
            history_value = history_value[:1021] + "..."
        embed.add_field(
            name=f"✏️ 編集履歴（最新 {min(len(edit_history), 5)} 件）",
            value=history_value,
            inline=False,
        )

    embed.set_footer(text=f"メッセージ ID: {record.proxy_msg_id}")
    return embed


def build_deleted_logs_embed(
    records: list[ProxyMessageRecord],
    *,
    page: int,
    total_count: int,
) -> discord.Embed:
    """削除済みプロキシメッセージの一覧 Embed を生成する。"""
    total_pages = max(1, (total_count + LOGS_PER_PAGE - 1) // LOGS_PER_PAGE)
    embed = discord.Embed(
        title="🗑️ 削除済みプロキシメッセージログ",
        description=f"全 {total_count} 件中（ページ {page + 1} / {total_pages}）",
        color=discord.Color.dark_red(),
    )
    if not records:
        embed.description = "削除されたプロキシメッセージの記録はまだないゾ。"
        return embed

    for rec in records:
        snippet = " ".join(rec.content.split())
        if len(snippet) > 120:
            snippet = snippet[:117] + "..."
        embed.add_field(
            name=f"ID: {rec.proxy_msg_id} | 削除: {rec.deleted_at or '不明'}",
            value=(
                f"**送信者**: <@{rec.author_id}> (`{rec.author_id}`) | <#{rec.channel_id}>\n"
                f"**内容**: {snippet or '(空)'}"
            ),
            inline=False,
        )
    return embed


class _AdminModal(discord.ui.Modal):
    """管理パネル系 Modal 共通のエラーハンドリングを提供する基底クラス。"""

    async def on_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        logger.exception("管理モーダル %s の処理中にエラーが発生しました", type(self).__name__, exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "処理中にエラーが発生したゾ。しばらくしてからやり直してくれよな～",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    "処理中にエラーが発生したゾ。しばらくしてからやり直してくれよな～",
                    ephemeral=True,
                )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass


class LookupMessageModal(_AdminModal, title="メッセージIDから送信者を確認"):
    """メッセージ ID（またはリンク）を入力して送信者・内容を照会するモーダル。"""

    msg_id_input = discord.ui.TextInput(
        label="メッセージ ID またはリンク",
        placeholder="例: 1234567890123456789",
        required=True,
        max_length=120,
    )

    def __init__(self, bot: YajuBot) -> None:
        super().__init__(timeout=180)
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None or not can_manage_bot(interaction.user, self.bot.storage, guild.id):
            await interaction.response.send_message(
                "この操作を実行する権限がないゾ。", ephemeral=True
            )
            return

        msg_id = parse_message_id(self.msg_id_input.value or "")
        if msg_id is None:
            await interaction.response.send_message(
                "有効なメッセージ ID またはメッセージリンクを入力してくれよな～",
                ephemeral=True,
            )
            return

        record = self.bot.storage.get_proxy_message(msg_id)
        if record is None or record.guild_id != guild.id:
            await interaction.response.send_message(
                f"メッセージ ID `{msg_id}` のプロキシ送信記録が見つからなかったゾ。",
                ephemeral=True,
            )
            return

        edit_history = self.bot.storage.get_edit_history(msg_id, limit=5)
        await interaction.response.send_message(
            embed=build_lookup_embed(record, edit_history=edit_history),
            ephemeral=True,
        )


class _AdminBaseView(discord.ui.View):
    """管理パネル系 View 共通のエラーハンドリングを提供する基底クラス。"""

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        if isinstance(error, discord.NotFound) and getattr(error, "code", None) == 10062:
            logger.debug("管理パネル操作の応答期限が切れました (10062)。")
            return
        if isinstance(error, discord.RateLimited) or (
            isinstance(error, discord.HTTPException) and getattr(error, "status", None) == 429
        ):
            logger.warning("管理パネル操作がレート制限されました: %s", error)
            msg = "レート制限冷えてるか～？ちょっと待ってからやり直してくれよな～頼むよ～"
        else:
            logger.exception(
                "管理パネル View (%s) の処理中にエラーが発生しました。",
                type(self).__name__,
                exc_info=error,
            )
            msg = "設定画面の処理中にエラーが発生したゾ。時間をおいて再度試してくれよな～"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass


class DeletedLogsView(_AdminBaseView):
    """削除済みログをページ切り替えしながら閲覧する View。"""

    def __init__(self, bot: YajuBot, guild_id: int, *, page: int = 0) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.page = page
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        total = self.bot.storage.count_deleted_logs(self.guild_id)
        total_pages = max(1, (total + LOGS_PER_PAGE - 1) // LOGS_PER_PAGE)
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= total_pages - 1

    def build_current_embed(self) -> discord.Embed:
        total = self.bot.storage.count_deleted_logs(self.guild_id)
        records = self.bot.storage.get_deleted_logs(
            self.guild_id, limit=LOGS_PER_PAGE, offset=self.page * LOGS_PER_PAGE
        )
        return build_deleted_logs_embed(records, page=self.page, total_count=total)

    @discord.ui.button(label="◀ 前へ", style=discord.ButtonStyle.secondary)
    async def prev_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            self.page = max(0, self.page - 1)
            self._sync_buttons()
            await asyncio.wait_for(interaction.response.edit_message(
                embed=self.build_current_embed(), view=self
            ), timeout=15.0)

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            total = self.bot.storage.count_deleted_logs(self.guild_id)
            max_page = max(0, (total - 1) // LOGS_PER_PAGE)
            self.page = min(max_page, self.page + 1)
            self._sync_buttons()
            await asyncio.wait_for(interaction.response.edit_message(
                embed=self.build_current_embed(), view=self
            ), timeout=15.0)

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class RoleSettingView(_AdminBaseView):
    """ロール設定用の個別サブ画面 View。"""

    def __init__(self, bot: YajuBot, guild_id: int, *, mode: str) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.mode = mode
        self.remove_selected = False
        select = discord.ui.RoleSelect(
            placeholder=ROLE_SETTING_CONFIG[mode]["placeholder"],
            min_values=0,
            max_values=25,
            row=0,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        raw_values = interaction.data.get("values", []) if interaction.data else []
        role_ids = [int(v) for v in raw_values]
        remove_mode = self.remove_selected
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if self.mode == "proxy":
            setter = self.bot.storage.set_proxy_roles
        elif self.mode == "admin":
            setter = self.bot.storage.set_admin_roles
        else:
            setter = self.bot.storage.set_stage_mod_roles

        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.mode == "admin" and not _can_manage_admin_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send(
                    "Bot 管理ロールの変更はサーバー管理者（Administrator）またはオーナーのみ実行できるゾ。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            current_settings = self.bot.storage.get_guild_settings(self.guild_id)
            if remove_mode and guild is not None:
                blocked_rm: list[str] = []
                for rid in role_ids:
                    role = guild.get_role(rid)
                    if role is None:
                        continue
                    hierarchy_err = _check_role_hierarchy(
                        guild, interaction.user, role, check_bot_hierarchy=False
                    )
                    if hierarchy_err is not None:
                        blocked_rm.append(f"• {hierarchy_err}")
                if blocked_rm:
                    await asyncio.wait_for(interaction.followup.send(
                        "以下のロールは権限順位により解除できないゾ：\n" + "\n".join(blocked_rm),
                        ephemeral=True,
                    ), timeout=15.0)
                    return
            if not remove_mode and guild is not None:
                user_assignable_ids = set(current_settings.self_assignable_role_ids) | set(
                    self.bot.storage.get_sub_role_plans(self.guild_id).keys()
                )
                blocked: list[str] = []
                valid_role_ids: list[int] = []
                for rid in role_ids:
                    role = guild.get_role(rid)
                    if role is None:
                        continue
                    if role.is_default():
                        blocked.append(f"• {role.mention}: `@everyone` ロールは設定できないゾ。")
                    elif role.managed:
                        blocked.append(
                            f"• {role.mention}: Bot・連携等で自動管理されているロールは設定できないゾ。"
                        )
                    elif rid in user_assignable_ids:
                        blocked.append(
                            f"• {role.mention}: 付け外し可能ロールまたはサブスクロールに登録済みのため権限ロールには設定できないゾ。"
                        )
                    else:
                        hierarchy_err = _check_role_hierarchy(
                            guild, interaction.user, role, check_bot_hierarchy=False
                        )
                        if hierarchy_err is not None:
                            blocked.append(f"• {hierarchy_err}")
                        else:
                            valid_role_ids.append(rid)
                if blocked:
                    await asyncio.wait_for(interaction.followup.send(
                        "以下のロールは設定できないゾ：\n" + "\n".join(blocked),
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                role_ids = valid_role_ids

            current_ids = getattr(
                current_settings,
                ROLE_SETTING_CONFIG[self.mode]["attr"],
            )
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            merged_ids = _merge_selected_ids(
                current_ids, role_ids, remove=remove_mode
            )
            settings = setter(self.guild_id, merged_ids)
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_role_setting_embed(settings, self.mode), view=self
            ), timeout=15.0)

    @discord.ui.button(
        label="選択を追加", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_selection_mode_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            prev_mode = self.remove_selected
            prev_label = button.label
            self.remove_selected = not prev_mode
            button.label = "選択を削除" if self.remove_selected else "選択を追加"
            try:
                current = self.bot.storage.get_guild_settings(self.guild_id)
                await asyncio.wait_for(interaction.response.edit_message(
                    embed=build_role_setting_embed(current, self.mode),
                    view=self,
                ), timeout=15.0)
            except Exception:
                self.remove_selected = prev_mode
                button.label = prev_label
                raise

    @discord.ui.button(label="全件解除", style=discord.ButtonStyle.danger, row=1)
    async def clear_roles_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        setter = {
            "proxy": self.bot.storage.set_proxy_roles,
            "admin": self.bot.storage.set_admin_roles,
            "stage_mod": self.bot.storage.set_stage_mod_roles,
        }[self.mode]
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("サーバー内で実行してくれよな～", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.mode == "admin" and not _can_manage_admin_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send(
                    "Bot 管理ロールの全件解除はサーバー管理者（Administrator）またはオーナーのみ実行できるゾ。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            if guild is not None:
                cur = self.bot.storage.get_guild_settings(self.guild_id)
                cur_ids = getattr(cur, ROLE_SETTING_CONFIG[self.mode]["attr"])
                blocked_rm: list[str] = []
                for rid in cur_ids:
                    role = guild.get_role(rid)
                    if role is not None:
                        hierarchy_err = _check_role_hierarchy(
                            guild, interaction.user, role, check_bot_hierarchy=False
                        )
                        if hierarchy_err is not None:
                            blocked_rm.append(f"• {hierarchy_err}")
                if blocked_rm:
                    await asyncio.wait_for(interaction.followup.send(
                        "自身より上位のロールが含まれるため全件解除できないゾ：\n" + "\n".join(blocked_rm),
                        ephemeral=True,
                    ), timeout=15.0)
                    return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = setter(self.guild_id, [])
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_role_setting_embed(settings, self.mode), view=self
            ), timeout=15.0)

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=1)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class LogChannelSettingView(_AdminBaseView):
    """編集・削除ログチャンネル設定用の個別サブ画面 View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[
            discord.ChannelType.text,
            discord.ChannelType.public_thread,
            discord.ChannelType.private_thread,
        ],
        placeholder="編集・削除ログを送信するチャンネルを選択",
        min_values=0,
        max_values=1,
        row=0,
    )
    async def log_channel_select(
        self, interaction: discord.Interaction, select: discord.ui.ChannelSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        channel_id = select.values[0].id if select.values else None
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.set_log_channel(self.guild_id, channel_id)
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_log_channel_setting_embed(settings), view=self
            ), timeout=15.0)

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=1)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class SelfRoleConfirmView(_AdminBaseView):
    """権限付きロールを付け外し対象に設定する際の警告確認 View。"""

    def __init__(
        self, bot: YajuBot, guild_id: int, pending_role_ids: list[int]
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.pending_role_ids = pending_role_ids
        self._in_progress = False
        self._decided = False

    @discord.ui.button(
        label="続行して設定を反映", style=discord.ButtonStyle.danger, row=0
    )
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if not _can_manage_discord_roles(guild, interaction.user):
            await interaction.response.send_message(
                "付け外し可能ロールの変更には「ロールの管理」または「管理者」権限が必要だゾ。",
                ephemeral=True,
            )
            return
        if self._decided or self.is_finished():
            await interaction.response.send_message(
                "すでに処理中または完了しているゾ。", ephemeral=True
            )
            return
        self._decided = True
        try:
            await interaction.response.defer()
        except Exception:
            self._decided = False
            raise
        completed = False
        try:
            async with _get_admin_guild_lock(self.guild_id):
                if self.is_finished():
                    return
                if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or not _can_manage_discord_roles(guild, interaction.user):
                    await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                    return
                self._in_progress = True
                cur_settings = self.bot.storage.get_guild_settings(self.guild_id)
                privileged_ids = (
                    set(cur_settings.admin_role_ids)
                    | set(cur_settings.stage_mod_role_ids)
                    | set(cur_settings.proxy_role_ids)
                )
                fresh_bot = await _fetch_fresh_bot_member(guild)
                valid_pending_role_ids: list[int] = []
                for rid in self.pending_role_ids:
                    role = guild.get_role(rid)
                    if role is None:
                        continue
                    if rid in privileged_ids:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} は Bot 管理・モデレーター・発信許可ロールに指定されているため設定できないゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                        return
                    if inspect_self_role(role, guild=guild).is_blocked:
                        await asyncio.wait_for(interaction.followup.send(
                            f"{role.mention} は高度な権限または管理対象外のため設定できないゾ。",
                            ephemeral=True,
                        ), timeout=15.0)
                        return
                    hierarchy_err = _check_role_hierarchy(
                        guild, interaction.user, role, bot_member=fresh_bot
                    )
                    if hierarchy_err is not None:
                        await asyncio.wait_for(interaction.followup.send(
                            hierarchy_err, ephemeral=True
                        ), timeout=15.0)
                        return
                    valid_pending_role_ids.append(rid)

                merged_ids = _merge_selected_ids(
                    cur_settings.self_assignable_role_ids, valid_pending_role_ids, remove=False
                )
                settings = await asyncio.to_thread(
                    self.bot.storage.set_self_assignable_roles,
                    self.guild_id,
                    merged_ids,
                )
                completed = True
                self.stop()
        finally:
            self._in_progress = False
            if not completed and not self.is_finished():
                self._decided = False
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        next_view = SelfRoleSettingView(self.bot, self.guild_id)
        try:
            await interaction.edit_original_response(
                embed=build_self_role_setting_embed(settings, prices),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            next_view.stop()
            try:
                await interaction.followup.send(
                    "設定は反映されたがパネル更新に失敗したゾ。`/admin panel` を開き直してくれよな～",
                    ephemeral=True,
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass

    @discord.ui.button(
        label="キャンセル", style=discord.ButtonStyle.secondary, row=0
    )
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self._decided or self._in_progress or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.send_message(
                "現在設定反映処理を実行中または完了済みのためキャンセルできないゾ。", ephemeral=True
            )
            return
        if self.is_finished():
            await interaction.response.defer()
            return
        self._decided = True
        next_view: SelfRoleSettingView | None = None
        try:
            settings = self.bot.storage.get_guild_settings(self.guild_id)
            prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
            next_view = SelfRoleSettingView(self.bot, self.guild_id)
            await interaction.response.edit_message(
                embed=build_self_role_setting_embed(settings, prices),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._decided = False
            if next_view is not None:
                next_view.stop()
        except Exception:
            self._decided = False
            if next_view is not None:
                next_view.stop()
            raise
        else:
            self.stop()


class SelfRolePriceModal(_AdminModal, title="買い切りロール価格の設定"):
    """付け外し可能ロールの非所持時買い切り価格を入力するモーダル。"""

    price_input: discord.ui.TextInput = discord.ui.TextInput(
        label="購入価格（タドコイン、0または空で非所持時購入不可）",
        placeholder="例: 1000（0 を入力すると非所持時は購入不可）",
        required=False,
        max_length=10,
    )

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        role: discord.Role,
        parent_view: SelfRolePurchaseSettingView,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.role = role
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        raw = (self.price_input.value or "").strip()
        if raw == "":
            price = 0
        else:
            try:
                price = int(raw)
            except ValueError:
                await interaction.response.send_message(
                    "0以上の整数を入力してくれよな～", ephemeral=True
                )
                return
        if price < 0 or price > 1_000_000_000:
            await interaction.response.send_message(
                "0〜1,000,000,000 の範囲の整数を指定してくれよな～", ephemeral=True
            )
            return

        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("サーバー内で実行してくれよな～", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or not _can_manage_discord_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send(
                    "買い切りロール価格の設定には「ロールの管理」または「管理者」権限が必要だゾ。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            fresh_role = guild.get_role(self.role.id)
            if price <= 0 and fresh_role is not None:
                hierarchy_err = _check_role_hierarchy(
                    guild, interaction.user, fresh_role, check_bot_hierarchy=False
                )
                if hierarchy_err is not None:
                    await asyncio.wait_for(interaction.followup.send(hierarchy_err, ephemeral=True), timeout=15.0)
                    return
            if price > 0:
                if fresh_role is None:
                    await asyncio.wait_for(interaction.followup.send(
                        "指定されたロールはすでに削除されているゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                settings = self.bot.storage.get_guild_settings(self.guild_id)
                privileged_ids = (
                    set(settings.admin_role_ids)
                    | set(settings.stage_mod_role_ids)
                    | set(settings.proxy_role_ids)
                )
                if fresh_role.id in privileged_ids:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は Bot 管理・モデレーター・発信許可ロールに指定されているため設定できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                if fresh_role.id not in settings.self_assignable_role_ids:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は付け外し可能ロールに含まれていないため設定できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                fresh_bot = await _fetch_fresh_bot_member(guild) if guild is not None else None
                fresh_role = guild.get_role(self.role.id) if guild is not None else fresh_role
                if fresh_role is None:
                    await asyncio.wait_for(interaction.followup.send(
                        "指定されたロールはすでに削除されているゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                inspection = inspect_self_role(fresh_role, guild=guild)
                if inspection.is_blocked:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は設定できないゾ: {' / '.join(inspection.blocked_reasons)}",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                if guild is not None:
                    hierarchy_err = _check_role_hierarchy(
                        guild, interaction.user, fresh_role, bot_member=fresh_bot
                    )
                    if hierarchy_err is not None:
                        await asyncio.wait_for(interaction.followup.send(hierarchy_err, ephemeral=True), timeout=15.0)
                        return
                current_price = self.bot.storage.get_self_role_purchase_prices(
                    self.guild_id
                ).get(self.role.id, 0)
                if current_price <= 0 and inspection.requires_confirmation:
                    confirm_view = SelfRolePriceConfirmView(
                        self.bot,
                        self.guild_id,
                        fresh_role,
                        price,
                        self.parent_view,
                    )
                    perms_text = ", ".join(inspection.warning_permissions[:15])
                    if len(inspection.warning_permissions) > 15:
                        perms_text += f" など計 {len(inspection.warning_permissions)} 件"
                    warn_embed = discord.Embed(
                        title="⚠️ 権限付き買い切りロールの確認",
                        description=(
                            f"{fresh_role.mention} には以下の権限またはチャンネル上書き権限が付与されているゾ:\n"
                            f"`{perms_text}`\n\n"
                            f"本当に **{price:,}** タドコインの買い切りロールとして公開してよいか確認してくれよな～"
                        ),
                        color=discord.Color.orange(),
                    )
                    await asyncio.wait_for(interaction.followup.send(
                        embed=warn_embed, view=confirm_view, ephemeral=True
                    ), timeout=15.0)
                    return

            await asyncio.to_thread(
                self.bot.storage.set_self_role_purchase_price,
                self.guild_id,
                self.role.id,
                price,
            )
            settings = self.bot.storage.get_guild_settings(self.guild_id)
            prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
            if self.parent_view.is_finished() or getattr(self.parent_view, "_transitioning", False):
                await asyncio.wait_for(interaction.followup.send(
                    f"{self.role.mention} の購入価格を更新したゾ（パネルは既に別画面へ遷移済みだゾ）。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            next_view = SelfRolePurchaseSettingView(
                self.bot,
                self.guild_id,
                guild=guild,
                page=self.parent_view.page,
            )
            try:
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=build_self_role_setting_embed(settings, prices, page=next_view.page),
                    view=next_view,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                self.parent_view.stop()



class SelfRolePriceConfirmView(_AdminBaseView):
    """警告権限を持つ買い切りロール公開時の最終確認 View。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        role: discord.Role,
        price: int,
        parent_view: SelfRolePurchaseSettingView,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.role = role
        self.price = price
        self.parent_view = parent_view
        self._decided = False

    @discord.ui.button(
        label="続行して買い切り公開", style=discord.ButtonStyle.danger, row=0
    )
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if (
            guild is None
            or not can_manage_bot(interaction.user, self.bot.storage, self.guild_id)
            or not _can_manage_discord_roles(guild, interaction.user)
        ):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self._decided or self.is_finished():
            await interaction.response.defer()
            return
        self._decided = True
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            self._decided = False
            return
        completed = False
        try:
            async with _get_admin_guild_lock(self.guild_id):
                if self.is_finished():
                    return
                if (
                    not can_manage_bot(interaction.user, self.bot.storage, self.guild_id)
                    or not _can_manage_discord_roles(guild, interaction.user)
                ):
                    await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                    return
                fresh_bot = await _fetch_fresh_bot_member(guild)
                fresh_role = guild.get_role(self.role.id)
                if fresh_role is None:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send("指定されたロールはすでに削除されているゾ。", ephemeral=True), timeout=15.0)
                    return
                cur_settings = self.bot.storage.get_guild_settings(self.guild_id)
                privileged_ids = (
                    set(cur_settings.admin_role_ids)
                    | set(cur_settings.stage_mod_role_ids)
                    | set(cur_settings.proxy_role_ids)
                )
                if fresh_role.id in privileged_ids:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は Bot 管理・モデレーター・発信許可ロールに指定されているため設定できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                if fresh_role.id not in cur_settings.self_assignable_role_ids:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は付け外し可能ロールに含まれていないため設定できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                inspection = inspect_self_role(fresh_role, guild=guild)
                if inspection.is_blocked:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は設定できないゾ: {' / '.join(inspection.blocked_reasons)}",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                hierarchy_err = _check_role_hierarchy(
                    guild, interaction.user, fresh_role, bot_member=fresh_bot
                )
                if hierarchy_err is not None:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send(hierarchy_err, ephemeral=True), timeout=15.0)
                    return
                await asyncio.to_thread(
                    self.bot.storage.set_self_role_purchase_price,
                    self.guild_id,
                    fresh_role.id,
                    self.price,
                )
                completed = True
                self.stop()
        finally:
            if not completed and not self.is_finished():
                self._decided = False
        try:
            await asyncio.wait_for(
                interaction.edit_original_response(
                    content=f"{self.role.mention} の買い切り価格を **{self.price:,}** タドコインに設定したゾ。",
                    embed=None,
                    view=None,
                ),
                timeout=15.0,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    @discord.ui.button(
        label="キャンセル", style=discord.ButtonStyle.secondary, row=0
    )
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self._decided or self.is_finished():
            await interaction.response.defer()
            return
        self._decided = True
        self.stop()
        try:
            await asyncio.wait_for(
                interaction.response.edit_message(
                    content="買い切りロール価格の設定をキャンセルしたゾ。",
                    embed=None,
                    view=None,
                ),
                timeout=15.0,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

class SelfRolePurchaseSettingView(_AdminBaseView):
    """付け外し可能ロールごとの非所持時購入可否・価格を設定する View。"""

    PAGE_SIZE = ROLE_LIST_PAGE_SIZE

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        *,
        guild: discord.Guild | None = None,
        page: int = 0,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        settings = bot.storage.get_guild_settings(guild_id)
        prices = bot.storage.get_self_role_purchase_prices(guild_id)
        role_ids = list(settings.self_assignable_role_ids)
        total_pages = max(1, (len(role_ids) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = max(0, min(page, total_pages - 1))

        chunk = role_ids[
            self.page * self.PAGE_SIZE : (self.page + 1) * self.PAGE_SIZE
        ]
        options: list[discord.SelectOption] = []
        for rid in chunk:
            role = guild.get_role(rid) if guild is not None else None
            role_name = role.name if role is not None else f"ロールID:{rid}"
            price = prices.get(rid, 0)
            desc = (
                f"現在: 買い切り可 ({price:,} タドコイン)"
                if price > 0
                else "現在: 非所持時は購入不可"
            )
            options.append(
                discord.SelectOption(
                    label=role_name[:100],
                    description=desc[:100],
                    value=str(rid),
                )
            )

        if options:
            select = discord.ui.Select(
                placeholder="価格を設定・変更するロールを選択",
                options=options,
                min_values=1,
                max_values=1,
                row=0,
            )
            select.callback = self._on_select_role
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

        back_btn = discord.ui.Button(
            label="◀ 付け外し設定に戻る",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        back_btn.callback = self._on_back
        self.add_item(back_btn)

    async def _on_select_role(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        raw_vals = interaction.data.get("values", []) if interaction.data else []
        if not raw_vals:
            return
        rid = int(raw_vals[0])
        role = guild.get_role(rid)
        if role is None:
            await interaction.response.send_message(
                "そのロールはサーバーに見つからないゾ。", ephemeral=True
            )
            return
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        current_price = prices.get(role.id, 0)
        inspection = inspect_self_role(role, guild=guild)
        if current_price <= 0 and inspection.is_blocked:
            await interaction.response.send_message(
                f"{role.mention} は設定できないゾ: {' / '.join(inspection.blocked_reasons)}",
                ephemeral=True,
            )
            return
        hierarchy_err = _check_role_hierarchy(
            guild,
            interaction.user,
            role,
            check_bot_hierarchy=False,
        )
        if hierarchy_err is not None:
            await interaction.response.send_message(hierarchy_err, ephemeral=True)
            return
        await interaction.response.send_modal(
            SelfRolePriceModal(self.bot, self.guild_id, role, self)
        )

    async def _on_prev_page(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        next_view = SelfRolePurchaseSettingView(
            self.bot, self.guild_id, guild=interaction.guild, page=self.page - 1
        )
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_self_role_setting_embed(settings, prices, page=next_view.page),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()

    async def _on_next_page(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        next_view = SelfRolePurchaseSettingView(
            self.bot, self.guild_id, guild=interaction.guild, page=self.page + 1
        )
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_self_role_setting_embed(settings, prices, page=next_view.page),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()

    async def _on_back(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        next_view = SelfRoleSettingView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_self_role_setting_embed(settings, prices),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class SelfRoleSettingView(_AdminBaseView):
    """ロール付け外し許可設定用の個別サブ画面 View。"""

    def __init__(self, bot: YajuBot, guild_id: int, *, page: int = 0) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.remove_selected = False
        self.page = max(0, page)
        settings = bot.storage.get_guild_settings(guild_id)
        self._sync_page_buttons(len(settings.self_assignable_role_ids))

    def _sync_page_buttons(self, total_items: int) -> int:
        total_pages = max(
            1, (total_items + ROLE_LIST_PAGE_SIZE - 1) // ROLE_LIST_PAGE_SIZE
        )
        self.page = max(0, min(self.page, total_pages - 1))
        self.prev_page_button.disabled = self.page <= 0
        self.next_page_button.disabled = self.page >= total_pages - 1
        return total_pages

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="付け外しを許可するロールを選択（全件解除は下のボタン）",
        min_values=0,
        max_values=25,
        row=0,
    )
    async def self_role_select(
        self, interaction: discord.Interaction, select: discord.ui.RoleSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return

        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("サーバー内で実行してくれよな～", ephemeral=True)
            return
        selected_roles: list[discord.Role] = list(select.values)
        if not selected_roles and guild is not None and interaction.data:
            for raw_id in interaction.data.get("values", []):
                role = guild.get_role(int(raw_id))
                if role is not None:
                    selected_roles.append(role)

        remove_mode = self.remove_selected
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or not _can_manage_discord_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send(
                    "付け外し可能ロールの変更には「ロールの管理」または「管理者」権限が必要だゾ。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            cur_settings = self.bot.storage.get_guild_settings(self.guild_id)
            privileged_ids = (
                set(cur_settings.admin_role_ids)
                | set(cur_settings.stage_mod_role_ids)
                | set(cur_settings.proxy_role_ids)
            )
            blocked_messages: list[str] = []
            warning_roles: list[tuple[discord.Role, list[str]]] = []
            if remove_mode and guild is not None:
                for role in selected_roles:
                    hierarchy_err = _check_role_hierarchy(
                        guild, interaction.user, role, check_bot_hierarchy=False
                    )
                    if hierarchy_err is not None:
                        blocked_messages.append(f"• {hierarchy_err}")
            elif not remove_mode:
                fresh_bot = await _fetch_fresh_bot_member(guild) if guild is not None else None
                refreshed_roles: list[discord.Role] = []
                for role in selected_roles:
                    latest_role = guild.get_role(role.id) if guild is not None else role
                    if latest_role is None:
                        blocked_messages.append(
                            f"• `{role.name}`: すでに削除されているため設定できないゾ。"
                        )
                        continue
                    refreshed_roles.append(latest_role)
                selected_roles = refreshed_roles
                for role in selected_roles:
                    if role.id in privileged_ids:
                        blocked_messages.append(
                            f"• {role.mention}: Bot 管理・モデレーター・発信許可ロールに設定されているため対象にできないゾ。"
                        )
                        continue
                    inspection = inspect_self_role(role, guild=guild)
                    if inspection.is_blocked:
                        blocked_messages.append(
                            f"• {role.mention}: {' / '.join(inspection.blocked_reasons)}"
                        )
                        continue
                    if guild is not None:
                        hierarchy_err = _check_role_hierarchy(
                            guild, interaction.user, role, bot_member=fresh_bot
                        )
                        if hierarchy_err is not None:
                            blocked_messages.append(f"• {hierarchy_err}")
                            continue
                    if inspection.requires_confirmation:
                        warning_roles.append((role, inspection.warning_permissions))

            if blocked_messages:
                msg_text = (
                    "以下のロールは高度な権限・順位制限または管理対象外のため、設定できないゾ：\n"
                    + "\n".join(blocked_messages)
                )
                if len(msg_text) > 1950:
                    msg_text = msg_text[:1935] + "\n…（以下省略）"
                await asyncio.wait_for(interaction.followup.send(msg_text, ephemeral=True), timeout=15.0)
                return

            selected_ids = [role.id for role in selected_roles]
            if warning_roles and not remove_mode:
                if self.is_finished() or getattr(self, "_transitioning", False):
                    return
                confirm_view = SelfRoleConfirmView(self.bot, self.guild_id, selected_ids)
                try:
                    await asyncio.wait_for(interaction.edit_original_response(
                        embed=build_self_role_warning_embed(warning_roles),
                        view=confirm_view,
                    ), timeout=15.0)
                except (
                    discord.NotFound,
                    discord.HTTPException,
                    discord.RateLimited,
                    aiohttp.ClientError,
                    TimeoutError,
                ):
                    confirm_view.stop()
                else:
                    self.stop()
                return

            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            role_ids = _merge_selected_ids(
                cur_settings.self_assignable_role_ids,
                selected_ids,
                remove=remove_mode,
            )
            settings = await asyncio.to_thread(
                self.bot.storage.set_self_assignable_roles,
                self.guild_id,
                role_ids,
            )
            prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_self_role_setting_embed(settings, prices),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(
        label="🔄 バックアップから復元",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def restore_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー情報を取得できないため復元できないゾ。", ephemeral=True
            )
            return
        if not _can_manage_discord_roles(guild, interaction.user):
            await interaction.response.send_message(
                "付け外し可能ロールの復元には「ロールの管理」または「管理者」権限が必要だゾ。",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or not _can_manage_discord_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            backup_role_ids = await asyncio.to_thread(
                self.bot.storage.get_role_backup_guild_role_ids, self.guild_id
            )
            backup_role_id_set = set(backup_role_ids)
            excluded_rids: set[int] = set()
            warning_excluded_names: list[str] = []
            fresh_bot = await _fetch_fresh_bot_member(guild)
            for role in guild.roles:
                audit_res = inspect_self_role(role, guild=guild)
                if (
                    audit_res.is_blocked
                    or audit_res.requires_confirmation
                    or _check_role_hierarchy(
                        guild, interaction.user, role, bot_member=fresh_bot
                    )
                    is not None
                ):
                    excluded_rids.add(role.id)
                    if (
                        role.id in backup_role_id_set
                        and not audit_res.is_blocked
                        and audit_res.requires_confirmation
                    ):
                        warning_excluded_names.append(role.name)
            for rid_int in backup_role_ids:
                if guild.get_role(rid_int) is None:
                    excluded_rids.add(rid_int)
            restored_guilds, restored_entries = await asyncio.to_thread(
                self.bot.storage.restore_role_toggle_backup,
                self.guild_id,
                excluded_role_ids=excluded_rids,
            )
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.get_guild_settings(self.guild_id)
            prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
            self._sync_page_buttons(len(settings.self_assignable_role_ids))
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_self_role_setting_embed(settings, prices, page=self.page), view=self
            ), timeout=15.0)
        warn_note = (
            "\n⚠️ 警告権限（チャンネル閲覧上書き等）を持つロールは確認バイパス防止のため復元から除外したゾ。必要なら手動で再選択してくれよな～"
            if warning_excluded_names
            else ""
        )
        await interaction.followup.send(
            f"バックアップから復元したゾ（設定復元: {restored_guilds}件 / ユーザー履歴復元: {restored_entries}件）。{warn_note}",
            ephemeral=True,
        )

    @discord.ui.button(
        label="選択を追加", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_selection_mode_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            prev_mode = self.remove_selected
            prev_label = button.label
            self.remove_selected = not prev_mode
            button.label = "選択を削除" if self.remove_selected else "選択を追加"
            try:
                current = self.bot.storage.get_guild_settings(self.guild_id)
                prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
                self._sync_page_buttons(len(current.self_assignable_role_ids))
                await asyncio.wait_for(interaction.response.edit_message(
                    embed=build_self_role_setting_embed(current, prices, page=self.page),
                    view=self,
                ), timeout=15.0)
            except Exception:
                self.remove_selected = prev_mode
                button.label = prev_label
                raise

    @discord.ui.button(label="全件解除", style=discord.ButtonStyle.danger, row=1)
    async def clear_roles_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("サーバー内で実行してくれよな～", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if not _can_manage_discord_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send(
                    "付け外し可能ロールの全件解除には「ロールの管理」または「管理者」権限が必要だゾ。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            if guild is not None:
                cur = self.bot.storage.get_guild_settings(self.guild_id)
                blocked_rm: list[str] = []
                for rid in cur.self_assignable_role_ids:
                    role = guild.get_role(rid)
                    if role is not None:
                        hierarchy_err = _check_role_hierarchy(
                            guild, interaction.user, role, check_bot_hierarchy=False
                        )
                        if hierarchy_err is not None:
                            blocked_rm.append(f"• {hierarchy_err}")
                if blocked_rm:
                    await asyncio.wait_for(interaction.followup.send(
                        "自身より上位のロールが含まれるため全件解除できないゾ：\n" + "\n".join(blocked_rm),
                        ephemeral=True,
                    ), timeout=15.0)
                    return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = await asyncio.to_thread(
                self.bot.storage.set_self_assignable_roles, self.guild_id, []
            )
            prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
            self._sync_page_buttons(len(settings.self_assignable_role_ids))
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_self_role_setting_embed(settings, prices, page=self.page), view=self
            ), timeout=15.0)

    @discord.ui.button(
        label="🧹 ユーザー履歴クリア",
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def clear_user_history_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        next_view = SelfRoleUserHistoryClearView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_self_role_user_history_clear_embed(),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()

    @discord.ui.button(
        label="◀ 前へ", style=discord.ButtonStyle.secondary, row=3
    )
    async def prev_page_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        self.page = max(0, self.page - 1)
        self._sync_page_buttons(len(settings.self_assignable_role_ids))
        await interaction.response.edit_message(
            embed=build_self_role_setting_embed(settings, prices, page=self.page),
            view=self,
        )

    @discord.ui.button(
        label="次へ ▶", style=discord.ButtonStyle.secondary, row=3
    )
    async def next_page_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        self.page += 1
        self._sync_page_buttons(len(settings.self_assignable_role_ids))
        await interaction.response.edit_message(
            embed=build_self_role_setting_embed(settings, prices, page=self.page),
            view=self,
        )

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=1)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()

    @discord.ui.button(
        label="💰 買い切り価格設定", style=discord.ButtonStyle.success, row=2
    )
    async def purchase_price_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        if not settings.self_assignable_role_ids:
            await interaction.response.send_message(
                "先に付け外しを許可するロールを追加してくれゾ。", ephemeral=True
            )
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        next_view = SelfRolePurchaseSettingView(
            self.bot, self.guild_id, guild=interaction.guild
        )
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_self_role_setting_embed(settings, prices),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


def build_self_role_user_history_clear_embed(
    *,
    selected_user_id: int | None = None,
    recorded_role_ids: set[int] | None = None,
    status_note: str | None = None,
) -> discord.Embed:
    """特定ユーザーの /role 付け外し履歴クリア画面用 Embed を生成する。"""
    embed = discord.Embed(
        title="🧹 ユーザー別ロール付け外し履歴クリア",
        description=(
            "指定ユーザーが `/role` で過去に外したロールの再付与履歴を DB とバックアップから消去するゾ。\n"
            "対象ユーザーを選択し、「履歴をクリアする」を押してくれよな～"
        ),
        color=discord.Color.orange(),
    )
    if selected_user_id is not None:
        role_ids = sorted(recorded_role_ids or ())
        embed.add_field(
            name="選択中のユーザー",
            value=f"<@{selected_user_id}> (`{selected_user_id}`)",
            inline=False,
        )
        embed.add_field(
            name=f"記録されている履歴ロール（{len(role_ids)}件）",
            value=_format_roles(role_ids, "履歴なし"),
            inline=False,
        )
    if status_note:
        embed.add_field(name="処理結果", value=status_note, inline=False)
    return embed


class SelfRoleUserHistoryClearView(_AdminBaseView):
    """特定ユーザーの /role 付け外し履歴を全消去する View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.selected_user_id: int | None = None
        self._in_progress = False
        self.confirm_clear_button.disabled = True

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="履歴をクリアする対象ユーザーを選択",
        min_values=1,
        max_values=1,
        row=0,
    )
    async def user_select(
        self, interaction: discord.Interaction, select: discord.ui.UserSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False):
            await interaction.response.defer()
            return
        if self._in_progress:
            await interaction.response.send_message(
                "現在履歴クリア処理を実行中のためユーザーを変更できないゾ。",
                ephemeral=True,
            )
            return
        target = select.values[0]
        target_id = target.id
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False) or self._in_progress:
                return
            prev_selected = self.selected_user_id
            prev_disabled = self.confirm_clear_button.disabled
            self.selected_user_id = target_id
            recorded = self.bot.storage.get_user_toggleable_roles(self.guild_id, target_id)
            self.confirm_clear_button.disabled = False
            try:
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=build_self_role_user_history_clear_embed(
                        selected_user_id=target_id,
                        recorded_role_ids=recorded,
                    ),
                    view=self,
                ), timeout=15.0)
            except Exception:
                self.selected_user_id = prev_selected
                self.confirm_clear_button.disabled = prev_disabled
                raise

    @discord.ui.button(
        label="履歴をクリアする",
        emoji="🗑️",
        style=discord.ButtonStyle.danger,
        row=1,
    )
    async def confirm_clear_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if not _can_manage_discord_roles(guild, interaction.user):
            await interaction.response.send_message(
                "ユーザー履歴のクリアには「ロールの管理」または「管理者」権限が必要だゾ。",
                ephemeral=True,
            )
            return
        if self.selected_user_id is None:
            await interaction.response.send_message(
                "先に対象ユーザーを選択してくれよな～", ephemeral=True
            )
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        if self._in_progress:
            await interaction.response.send_message(
                "現在履歴クリア処理を実行中だゾ。", ephemeral=True
            )
            return
        target_id = self.selected_user_id
        self._in_progress = True
        try:
            await asyncio.wait_for(interaction.response.defer(), timeout=15.0)
            async with _get_role_user_lock(self.guild_id, target_id):
                if self.is_finished() or getattr(self, "_transitioning", False):
                    return
                if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or not _can_manage_discord_roles(guild, interaction.user):
                    await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                    return
                is_caller_owner = (
                    interaction.user.id == get_owner_user_id()
                    or interaction.user.id == guild.owner_id
                )
                if (
                    target_id == guild.owner_id
                    and target_id != interaction.user.id
                    and not is_caller_owner
                ):
                    await asyncio.wait_for(interaction.followup.send(
                        "サーバーオーナーの履歴はクリアできないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                target_member = None
                if not is_caller_owner and target_id != interaction.user.id:
                    fetch_member_fn = getattr(guild, "fetch_member", None)
                    if callable(fetch_member_fn):
                        try:
                            target_member = await asyncio.wait_for(fetch_member_fn(target_id), timeout=15.0)
                        except discord.NotFound:
                            target_member = None
                        except (discord.Forbidden, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                            await asyncio.wait_for(interaction.followup.send(
                                "対象メンバーの最新ロール情報を取得できなかったため安全のため中断したゾ。少し待ってから再試行してくれよな～",
                                ephemeral=True,
                            ), timeout=15.0)
                            return
                    else:
                        target_member = guild.get_member(target_id)
                if (
                    target_member is not None
                    and target_member.id != interaction.user.id
                    and not is_caller_owner
                ):
                    target_top = getattr(target_member, "top_role", None)
                    if target_top is not None:
                        member_hierarchy_err = _check_role_hierarchy(
                            guild, interaction.user, target_top, check_bot_hierarchy=False
                        )
                        if member_hierarchy_err is not None:
                            await asyncio.wait_for(interaction.followup.send(
                                f"自身と同等以上の上位メンバーの履歴はクリアできないゾ（{member_hierarchy_err}）。",
                                ephemeral=True,
                            ), timeout=15.0)
                            return
                recorded_rids = self.bot.storage.get_user_toggleable_roles(
                    self.guild_id, target_id
                )
                blocked_hist: list[str] = []
                for rid in recorded_rids:
                    role = guild.get_role(rid)
                    if role is not None:
                        herr = _check_role_hierarchy(
                            guild, interaction.user, role, check_bot_hierarchy=False
                        )
                        if herr is not None:
                            blocked_hist.append(f"• {herr}")
                if blocked_hist:
                    await asyncio.wait_for(interaction.followup.send(
                        "自身より上位のロールが履歴に含まれるためクリアできないゾ：\n" + "\n".join(blocked_hist),
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                deleted = await asyncio.to_thread(
                    self.bot.storage.clear_user_toggleable_roles,
                    self.guild_id,
                    target_id,
                )
            if self.is_finished():
                return
            await asyncio.wait_for(
                interaction.edit_original_response(
                    embed=build_self_role_user_history_clear_embed(
                        selected_user_id=target_id,
                        recorded_role_ids=set(),
                        status_note=(
                            f"<@{target_id}> のロール付け外し履歴（DB {deleted} 件およびバックアップ）をクリアしたゾ。"
                        ),
                    ),
                    view=self,
                ),
                timeout=15.0,
            )
        finally:
            self._in_progress = False

    @discord.ui.button(
        label="◀ ロール付け外し設定に戻る",
        style=discord.ButtonStyle.primary,
        row=1,
    )
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        if self._in_progress:
            await interaction.response.send_message(
                "現在履歴クリア処理を実行中のため戻れないゾ。", ephemeral=True
            )
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
        next_view = SelfRoleSettingView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_self_role_setting_embed(settings, prices),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class TadocoinExcludedChannelView(_AdminBaseView):
    """タドコイン獲得例外チャンネル設定 View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.remove_selected = False
        self._displayed_inverted = bot.storage.get_guild_settings(
            guild_id
        ).tadocoin_excluded_channels_inverted

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[
            discord.ChannelType.text,
            discord.ChannelType.public_thread,
            discord.ChannelType.private_thread,
        ],
        placeholder="タドコイン獲得対象外にするチャンネルを選択",
        min_values=0,
        max_values=25,
        row=0,
    )
    async def excluded_channel_select(
        self, interaction: discord.Interaction, select: discord.ui.ChannelSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        remove_mode = self.remove_selected
        selected_ids = [channel.id for channel in select.values]
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            current_ids = self.bot.storage.get_guild_settings(
                self.guild_id
            ).tadocoin_excluded_channel_ids
            channel_ids = _merge_selected_ids(
                current_ids,
                selected_ids,
                remove=remove_mode,
            )
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.set_tadocoin_excluded_channels(
                self.guild_id, channel_ids
            )
            self._displayed_inverted = settings.tadocoin_excluded_channels_inverted
            await asyncio.wait_for(interaction.edit_original_response(
                content=None, embed=build_tadocoin_excluded_embed(settings), view=self
            ), timeout=15.0)

    @discord.ui.button(
        label="選択を追加", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_selection_mode_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            prev_mode = self.remove_selected
            prev_label = button.label
            self.remove_selected = not prev_mode
            button.label = "選択を削除" if self.remove_selected else "選択を追加"
            try:
                current = self.bot.storage.get_guild_settings(self.guild_id)
                self._displayed_inverted = current.tadocoin_excluded_channels_inverted
                await asyncio.wait_for(interaction.response.edit_message(
                    content=None,
                    embed=build_tadocoin_excluded_embed(current),
                    view=self,
                ), timeout=15.0)
            except Exception:
                self.remove_selected = prev_mode
                button.label = prev_label
                raise

    @discord.ui.button(label="全件解除", style=discord.ButtonStyle.danger, row=1)
    async def clear_channels_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.set_tadocoin_excluded_channels(
                self.guild_id, []
            )
            self._displayed_inverted = settings.tadocoin_excluded_channels_inverted
            await asyncio.wait_for(interaction.edit_original_response(
                content=None, embed=build_tadocoin_excluded_embed(settings), view=self
            ), timeout=15.0)

    @discord.ui.button(
        label="反転モード切替", emoji="🔄", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_invert_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            target_inverted = not self._displayed_inverted
            settings = self.bot.storage.set_tadocoin_excluded_channels_inverted(
                self.guild_id, target_inverted
            )
            self._displayed_inverted = settings.tadocoin_excluded_channels_inverted
            mode_text = (
                "ON（選択チャンネル**のみ**獲得可能）"
                if settings.tadocoin_excluded_channels_inverted
                else "OFF（選択チャンネルを除外）"
            )
            await asyncio.wait_for(interaction.edit_original_response(
                content=f"🔄 反転モード: **{mode_text}**",
                embed=build_tadocoin_excluded_embed(settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=1)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                content=None,
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class FunCommandChannelView(_AdminBaseView):
    """コマンド使用チャンネル制限（代理送信以外）設定 View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.remove_selected = False
        self._displayed_inverted = bot.storage.get_guild_settings(
            guild_id
        ).fun_command_channels_inverted

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[
            discord.ChannelType.text,
            discord.ChannelType.news,
            discord.ChannelType.public_thread,
            discord.ChannelType.private_thread,
            discord.ChannelType.category,
        ],
        placeholder="対象にするチャンネル・カテゴリを選択",
        min_values=0,
        max_values=25,
        row=0,
    )
    async def fun_channel_select(
        self, interaction: discord.Interaction, select: discord.ui.ChannelSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        remove_mode = self.remove_selected
        selected_ids = [channel.id for channel in select.values]
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(
                    interaction.followup.send("権限がないゾ。", ephemeral=True),
                    timeout=15.0,
                )
                return
            current_ids = self.bot.storage.get_guild_settings(
                self.guild_id
            ).fun_command_channel_ids
            channel_ids = _merge_selected_ids(
                current_ids,
                selected_ids,
                remove=remove_mode,
            )
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.set_fun_command_channels(
                self.guild_id, channel_ids
            )
            self._displayed_inverted = settings.fun_command_channels_inverted
            await asyncio.wait_for(
                interaction.edit_original_response(
                    content=None,
                    embed=build_fun_command_channels_embed(settings),
                    view=self,
                ),
                timeout=15.0,
            )

    @discord.ui.button(
        label="選択を追加", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_selection_mode_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if (
            self.is_finished()
            or getattr(self, "_transitioning", False)
            or _get_admin_guild_lock(self.guild_id).locked()
        ):
            await interaction.response.defer()
            return
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            prev_mode = self.remove_selected
            prev_label = button.label
            self.remove_selected = not prev_mode
            button.label = "選択を削除" if self.remove_selected else "選択を追加"
            try:
                current = self.bot.storage.get_guild_settings(self.guild_id)
                self._displayed_inverted = current.fun_command_channels_inverted
                await asyncio.wait_for(
                    interaction.response.edit_message(
                        content=None,
                        embed=build_fun_command_channels_embed(current),
                        view=self,
                    ),
                    timeout=15.0,
                )
            except Exception:
                self.remove_selected = prev_mode
                button.label = prev_label
                raise

    @discord.ui.button(label="全件解除", style=discord.ButtonStyle.danger, row=1)
    async def clear_channels_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(
                    interaction.followup.send("権限がないゾ。", ephemeral=True),
                    timeout=15.0,
                )
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.set_fun_command_channels(self.guild_id, [])
            self._displayed_inverted = settings.fun_command_channels_inverted
            await asyncio.wait_for(
                interaction.edit_original_response(
                    content=None,
                    embed=build_fun_command_channels_embed(settings),
                    view=self,
                ),
                timeout=15.0,
            )

    @discord.ui.button(
        label="反転モード切替", emoji="🔄", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_invert_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(
                    interaction.followup.send("権限がないゾ。", ephemeral=True),
                    timeout=15.0,
                )
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            target_inverted = not self._displayed_inverted
            settings = self.bot.storage.set_fun_command_channels_inverted(
                self.guild_id, target_inverted
            )
            self._displayed_inverted = settings.fun_command_channels_inverted
            mode_text = (
                "ON（選択チャンネルで**使用禁止**）"
                if settings.fun_command_channels_inverted
                else "OFF（選択チャンネル**のみ**使用可能）"
            )
            await asyncio.wait_for(
                interaction.edit_original_response(
                    content=f"🔄 反転モード: **{mode_text}**",
                    embed=build_fun_command_channels_embed(settings),
                    view=self,
                ),
                timeout=15.0,
            )

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=1)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if (
            self.is_finished()
            or getattr(self, "_transitioning", False)
            or _get_admin_guild_lock(self.guild_id).locked()
        ):
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                content=None,
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (
            discord.NotFound,
            discord.HTTPException,
            aiohttp.ClientError,
            discord.RateLimited,
            TimeoutError,
        ):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class TadocoinOverrideModal(_AdminModal, title="タドコイン所持数の上書き"):
    """対象ユーザーのタドコイン所持数を入力するモーダル。"""

    amount_input: discord.ui.TextInput = discord.ui.TextInput(
        label="新しいタドコイン所持数（0以上の整数）",
        placeholder="例: 1000",
        required=True,
        max_length=12,
    )

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        target_user: discord.abc.User,
        parent_view: TadocoinOverrideView,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.target_user = target_user
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None or not _can_manage_admin_roles(guild, interaction.user):
            await interaction.response.send_message(
                "タドコイン残高の上書きにはサーバーの「管理者」権限が必要だゾ。",
                ephemeral=True,
            )
            return
        raw = (self.amount_input.value or "").strip()
        try:
            amount = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "0以上の整数を入力してくれよな～", ephemeral=True
            )
            return
        if amount < 0 or amount > 1_000_000_000:
            await interaction.response.send_message(
                "0〜1,000,000,000 の範囲の整数を指定してくれよな～", ephemeral=True
            )
            return
        if getattr(self.target_user, "bot", False):
            await interaction.response.send_message(
                "Bot アカウントのタドコインは変更できないゾ。", ephemeral=True
            )
            return

        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or (
                interaction.guild is not None and not _can_manage_admin_roles(interaction.guild, interaction.user)
            ):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            new_balance = self.bot.storage.set_tadocoin(
                self.guild_id, self.target_user.id, amount
            )
            if self.parent_view.is_finished() or getattr(self.parent_view, "_transitioning", False):
                await asyncio.wait_for(interaction.followup.send(
                    f"<@{self.target_user.id}> のタドコイン残高を **{new_balance:,}** 枚に更新したゾ。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_tadocoin_override_embed(
                    last_updated=(self.target_user.id, new_balance)
                ),
                view=self.parent_view,
            ), timeout=15.0)


class TadocoinOverrideView(_AdminBaseView):
    """対象ユーザーを選んでタドコイン所持数を上書きする View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="タドコインを上書きするユーザーを選択",
        min_values=1,
        max_values=1,
        row=0,
    )
    async def user_select(
        self, interaction: discord.Interaction, select: discord.ui.UserSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None or not _can_manage_admin_roles(guild, interaction.user):
            await interaction.response.send_message(
                "タドコイン残高の上書きにはサーバーの「管理者」権限が必要だゾ。",
                ephemeral=True,
            )
            return
        target = select.values[0]
        await interaction.response.send_modal(
            TadocoinOverrideModal(self.bot, self.guild_id, target, self)
        )

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=1)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class SubRoleCostModal(_AdminModal, title="サブスクロール週額の設定"):
    """サブスクロールの毎週引き落とし額を入力するモーダル。"""

    cost_input: discord.ui.TextInput = discord.ui.TextInput(
        label="毎週の引き落としタドコイン数（0で解除）",
        placeholder="例: 500（0 を入力するとこのロールのプランを削除）",
        required=True,
        max_length=10,
    )

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        role: discord.Role,
        parent_view: SubRolePlanView,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.role = role
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        raw = (self.cost_input.value or "").strip()
        try:
            cost = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "0以上の整数を入力してくれよな～", ephemeral=True
            )
            return
        if cost < 0 or cost > 1_000_000_000:
            await interaction.response.send_message(
                "0〜1,000,000,000 の範囲の整数を指定してくれよな～", ephemeral=True
            )
            return

        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("サーバー内で実行してくれよな～", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or not _can_manage_discord_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send(
                    "サブスクロールの設定には「ロールの管理」または「管理者」権限が必要だゾ。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            fresh_role = guild.get_role(self.role.id)
            if cost <= 0 and fresh_role is not None:
                hierarchy_err = _check_role_hierarchy(
                    guild, interaction.user, fresh_role, check_bot_hierarchy=False
                )
                if hierarchy_err is not None:
                    await asyncio.wait_for(interaction.followup.send(hierarchy_err, ephemeral=True), timeout=15.0)
                    return
            if cost > 0:
                cur_settings = self.bot.storage.get_guild_settings(self.guild_id)
                privileged_ids = (
                    set(cur_settings.admin_role_ids)
                    | set(cur_settings.stage_mod_role_ids)
                    | set(cur_settings.proxy_role_ids)
                )
                if fresh_role is None:
                    await asyncio.wait_for(interaction.followup.send(
                        "指定されたロールはすでに削除されているゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                if fresh_role.id in privileged_ids:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は Bot 管理・モデレーター・発信許可ロールに指定されているためサブスクロールに設定できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                fresh_bot = await _fetch_fresh_bot_member(guild) if guild is not None else None
                fresh_role = guild.get_role(self.role.id) if guild is not None else fresh_role
                if fresh_role is None:
                    await asyncio.wait_for(interaction.followup.send(
                        "指定されたロールはすでに削除されているゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                inspection = inspect_self_role(fresh_role, guild=guild)
                if inspection.is_blocked:
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は設定できないゾ: {' / '.join(inspection.blocked_reasons)}",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                if guild is not None:
                    hierarchy_err = _check_role_hierarchy(
                        guild, interaction.user, fresh_role, bot_member=fresh_bot
                    )
                    if hierarchy_err is not None:
                        await asyncio.wait_for(interaction.followup.send(hierarchy_err, ephemeral=True), timeout=15.0)
                        return
                if inspection.requires_confirmation and self.role.id not in self.bot.storage.get_sub_role_plans(self.guild_id):
                    confirm_view = SubRoleConfirmView(
                        self.bot,
                        self.guild_id,
                        fresh_role,
                        cost,
                        self.parent_view,
                    )
                    perms_text = ", ".join(inspection.warning_permissions[:15])
                    if len(inspection.warning_permissions) > 15:
                        perms_text += f" など計 {len(inspection.warning_permissions)} 件"
                    warn_embed = discord.Embed(
                        title="⚠️ 権限付きサブスクロールの確認",
                        description=(
                            f"{fresh_role.mention} には以下の権限またはチャンネル上書き権限が付与されているゾ:\n"
                            f"`{perms_text}`\n\n"
                            f"本当に週額 **{cost:,}** タドコインのサブスクロールとして公開してよいか確認してくれよな～"
                        ),
                        color=discord.Color.orange(),
                    )
                    await asyncio.wait_for(interaction.followup.send(
                        embed=warn_embed, view=confirm_view, ephemeral=True
                    ), timeout=15.0)
                    return

            self.bot.storage.set_sub_role_plan(self.guild_id, self.role.id, cost)
        if cost <= 0:
            try:
                from yajubot.cogs.tadocoin import revoke_deleted_sub_role
                task = asyncio.get_running_loop().create_task(
                    revoke_deleted_sub_role(self.bot, self.guild_id, self.role.id)
                )
                _ADMIN_BACKGROUND_TASKS.add(task)

                def _on_revoke_done(t: asyncio.Task[None]) -> None:
                    _ADMIN_BACKGROUND_TASKS.discard(t)
                    if not t.cancelled():
                        exc = t.exception()
                        if exc is not None:
                            logger.error(
                                "削除済みサブスクロールの剥奪タスクで例外が発生しました (guild=%s, role=%s): %s",
                                self.guild_id,
                                self.role.id,
                                exc,
                            )

                task.add_done_callback(_on_revoke_done)
            except RuntimeError:
                pass
        async with _get_admin_guild_lock(self.guild_id):
            if self.parent_view.is_finished() or getattr(self.parent_view, "_transitioning", False):
                await asyncio.wait_for(interaction.followup.send(
                    f"{self.role.mention} のサブスク設定を更新したゾ（パネルは既に別画面へ遷移済みだゾ）。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            try:
                self.parent_view._sync_page_buttons(
                    len(self.bot.storage.get_sub_role_plans(self.guild_id))
                )
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=build_sub_role_plan_embed(
                        self.bot, self.guild_id, page=self.parent_view.page
                    ),
                    view=self.parent_view,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                pass


class SubRoleConfirmView(_AdminBaseView):
    """警告権限を持つサブスクロール登録時の最終確認 View。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        role: discord.Role,
        cost: int,
        parent_view: SubRolePlanView,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.role = role
        self.cost = cost
        self.parent_view = parent_view
        self._decided = False

    @discord.ui.button(
        label="続行してサブスク公開", style=discord.ButtonStyle.danger, row=0
    )
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if (
            guild is None
            or not can_manage_bot(interaction.user, self.bot.storage, self.guild_id)
            or not _can_manage_discord_roles(guild, interaction.user)
        ):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self._decided or self.is_finished():
            await interaction.response.defer()
            return
        self._decided = True
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            self._decided = False
            return
        completed = False
        try:
            async with _get_admin_guild_lock(self.guild_id):
                if self.is_finished():
                    return
                if (
                    not can_manage_bot(interaction.user, self.bot.storage, self.guild_id)
                    or not _can_manage_discord_roles(guild, interaction.user)
                ):
                    await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                    return
                fresh_bot = await _fetch_fresh_bot_member(guild)
                fresh_role = guild.get_role(self.role.id)
                if fresh_role is None:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send("指定されたロールはすでに削除されているゾ。", ephemeral=True), timeout=15.0)
                    return
                cur_settings = self.bot.storage.get_guild_settings(self.guild_id)
                privileged_ids = (
                    set(cur_settings.admin_role_ids)
                    | set(cur_settings.stage_mod_role_ids)
                    | set(cur_settings.proxy_role_ids)
                )
                if fresh_role.id in privileged_ids:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は Bot 管理・モデレーター・発信許可ロールに指定されているためサブスクロールに設定できないゾ。",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                inspection = inspect_self_role(fresh_role, guild=guild)
                if inspection.is_blocked:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send(
                        f"{fresh_role.mention} は設定できないゾ: {' / '.join(inspection.blocked_reasons)}",
                        ephemeral=True,
                    ), timeout=15.0)
                    return
                hierarchy_err = _check_role_hierarchy(
                    guild, interaction.user, fresh_role, bot_member=fresh_bot
                )
                if hierarchy_err is not None:
                    self.stop()
                    await asyncio.wait_for(interaction.followup.send(hierarchy_err, ephemeral=True), timeout=15.0)
                    return
                self.bot.storage.set_sub_role_plan(self.guild_id, fresh_role.id, self.cost)
                completed = True
                self.stop()
        finally:
            if not completed and not self.is_finished():
                self._decided = False
        try:
            await interaction.edit_original_response(
                content=f"{self.role.mention} を週額 **{self.cost:,}** タドコインのサブスクロールとして設定したゾ。",
                embed=None,
                view=None,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass

    @discord.ui.button(
        label="キャンセル", style=discord.ButtonStyle.secondary, row=0
    )
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self._decided or self.is_finished():
            await interaction.response.defer()
            return
        self._decided = True
        self.stop()
        try:
            await interaction.response.edit_message(
                content="サブスクロールの設定をキャンセルしたゾ。",
                embed=None,
                view=None,
            )
        except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            pass


class SubRolePlanView(_AdminBaseView):
    """サブスクロールのロール・週額設定 View。"""

    def __init__(self, bot: YajuBot, guild_id: int, *, page: int = 0) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.page = max(0, page)
        self._sync_page_buttons(len(bot.storage.get_sub_role_plans(guild_id)))

    def _sync_page_buttons(self, total_items: int) -> int:
        total_pages = max(
            1, (total_items + ROLE_LIST_PAGE_SIZE - 1) // ROLE_LIST_PAGE_SIZE
        )
        self.page = max(0, min(self.page, total_pages - 1))
        self.prev_page_button.disabled = self.page <= 0
        self.next_page_button.disabled = self.page >= total_pages - 1
        return total_pages

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="サブスク対象にするロールを選択（週額設定・解除）",
        min_values=1,
        max_values=1,
        row=0,
    )
    async def role_select(
        self, interaction: discord.Interaction, select: discord.ui.RoleSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        role = select.values[0]
        existing_plans = self.bot.storage.get_sub_role_plans(self.guild_id)
        is_existing_plan = role.id in existing_plans
        if not is_existing_plan:
            cur_settings = self.bot.storage.get_guild_settings(self.guild_id)
            privileged_ids = (
                set(cur_settings.admin_role_ids)
                | set(cur_settings.stage_mod_role_ids)
                | set(cur_settings.proxy_role_ids)
            )
            if role.id in privileged_ids:
                await interaction.response.send_message(
                    f"{role.mention} は Bot 管理・モデレーター・発信許可ロールに指定されているためサブスクロールに設定できないゾ。",
                    ephemeral=True,
                )
                return
            inspection = inspect_self_role(role, guild=interaction.guild)
            if inspection.is_blocked:
                await interaction.response.send_message(
                    f"{role.mention} は設定できないゾ: {' / '.join(inspection.blocked_reasons)}",
                    ephemeral=True,
                )
                return
            if interaction.guild is not None:
                hierarchy_err = _check_role_hierarchy(
                    interaction.guild, interaction.user, role, check_bot_hierarchy=False
                )
                if hierarchy_err is not None:
                    await interaction.response.send_message(hierarchy_err, ephemeral=True)
                    return
        await interaction.response.send_modal(
            SubRoleCostModal(self.bot, self.guild_id, role, self)
        )

    @discord.ui.button(
        label="🧹 削除済みロール整理", style=discord.ButtonStyle.secondary, row=1
    )
    async def cleanup_deleted_roles_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return
        if not _can_manage_discord_roles(guild, interaction.user):
            await interaction.response.send_message(
                "サブスクロールの整理には「ロールの管理」または「管理者」権限が必要だゾ。",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        removed_ids: list[int] = []
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id) or not _can_manage_discord_roles(guild, interaction.user):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            plans = self.bot.storage.get_sub_role_plans(self.guild_id)
            for rid in list(plans.keys()):
                if guild.get_role(rid) is None:
                    self.bot.storage.set_sub_role_plan(self.guild_id, rid, 0)
                    removed_ids.append(rid)
            if removed_ids:
                removed_set = set(removed_ids)
                for gid, uid, rid, _next_ts in self.bot.storage.get_all_subscriptions(guild_id=self.guild_id):
                    if rid in removed_set:
                        self.bot.storage.unsubscribe_user_role(gid, uid, rid)
            if not self.is_finished() and not getattr(self, "_transitioning", False):
                self._sync_page_buttons(
                    len(self.bot.storage.get_sub_role_plans(self.guild_id))
                )
                try:
                    await asyncio.wait_for(interaction.edit_original_response(
                        embed=build_sub_role_plan_embed(
                            self.bot, self.guild_id, page=self.page
                        ),
                        view=self,
                    ), timeout=15.0)
                except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                    pass
        msg = (
            f"Discord 上から削除済みのサブスクロール {len(removed_ids)} 件を整理したゾ。"
            if removed_ids
            else "削除済みのサブスクロールは見つからなかったゾ。"
        )
        try:
            await interaction.followup.send(msg, ephemeral=True)
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            pass

    @discord.ui.button(
        label="◀ 前へ", style=discord.ButtonStyle.secondary, row=2
    )
    async def prev_page_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        plans = self.bot.storage.get_sub_role_plans(self.guild_id)
        self.page = max(0, self.page - 1)
        self._sync_page_buttons(len(plans))
        await interaction.response.edit_message(
            embed=build_sub_role_plan_embed(self.bot, self.guild_id, page=self.page),
            view=self,
        )

    @discord.ui.button(
        label="次へ ▶", style=discord.ButtonStyle.secondary, row=2
    )
    async def next_page_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        plans = self.bot.storage.get_sub_role_plans(self.guild_id)
        self.page += 1
        self._sync_page_buttons(len(plans))
        await interaction.response.edit_message(
            embed=build_sub_role_plan_embed(self.bot, self.guild_id, page=self.page),
            view=self,
        )

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=1)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


class AdminPanelView(_AdminBaseView):
    """管理設定パネル（プルダウンから各設定・管理画面へ遷移）の View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        settings = self.bot.storage.get_guild_settings(guild_id)
        self._displayed_allow_general = settings.allow_general_users
        self._sync_toggle_button(settings.allow_general_users)
        self._displayed_tatsu_migration = settings.tatsu_migration_enabled
        self._sync_tatsu_toggle_button(settings.tatsu_migration_enabled)

    def _sync_toggle_button(self, allow_general_users: bool) -> None:
        self._displayed_allow_general = allow_general_users
        if allow_general_users:
            self.toggle_general_users.label = "一般ユーザー使用: 許可（クリックで制限）"
            self.toggle_general_users.style = discord.ButtonStyle.success
        else:
            self.toggle_general_users.label = "一般ユーザー使用: 拒否（クリックで許可）"
            self.toggle_general_users.style = discord.ButtonStyle.danger

    def _sync_tatsu_toggle_button(self, enabled: bool) -> None:
        self._displayed_tatsu_migration = enabled
        if enabled:
            self.toggle_tatsu_migration.label = "Tatsu移行: 受付中（クリックで停止）"
            self.toggle_tatsu_migration.style = discord.ButtonStyle.success
        else:
            self.toggle_tatsu_migration.label = "Tatsu移行: 停止中（クリックで再開）"
            self.toggle_tatsu_migration.style = discord.ButtonStyle.danger

    @discord.ui.button(
        label="一般ユーザー使用: 許可（クリックで制限）",
        style=discord.ButtonStyle.success,
        row=1,
    )
    async def toggle_general_users(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False):
            await interaction.response.defer()
            return
        lock = _get_admin_guild_lock(self.guild_id)
        deferred = False
        if lock.locked():
            await interaction.response.defer()
            deferred = True
        async with lock:
            if self.is_finished() or getattr(self, "_transitioning", False):
                if not deferred:
                    try:
                        await asyncio.wait_for(interaction.response.defer(), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                return
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                if deferred:
                    await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                else:
                    await asyncio.wait_for(interaction.response.send_message("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            db_prev = self.bot.storage.get_guild_settings(self.guild_id)
            prev_allow = self._displayed_allow_general
            prev_tatsu = self._displayed_tatsu_migration
            target_allow = not self._displayed_allow_general
            updated = self.bot.storage.set_allow_general_users(
                self.guild_id, target_allow
            )
            self._sync_toggle_button(updated.allow_general_users)
            self._sync_tatsu_toggle_button(updated.tatsu_migration_enabled)
            try:
                if deferred:
                    await asyncio.wait_for(interaction.edit_original_response(
                        embed=build_settings_embed(updated),
                        view=self,
                    ), timeout=15.0)
                else:
                    await asyncio.wait_for(interaction.response.edit_message(
                        embed=build_settings_embed(updated),
                        view=self,
                    ), timeout=15.0)
            except Exception:
                self.bot.storage.set_allow_general_users(
                    self.guild_id, db_prev.allow_general_users
                )
                self._sync_toggle_button(prev_allow)
                self._sync_tatsu_toggle_button(prev_tatsu)
                raise

    @discord.ui.button(
        label="Tatsu移行: 受付中（クリックで停止）",
        style=discord.ButtonStyle.success,
        row=1,
    )
    async def toggle_tatsu_migration(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False):
            await interaction.response.defer()
            return
        lock = _get_admin_guild_lock(self.guild_id)
        deferred = False
        if lock.locked():
            await interaction.response.defer()
            deferred = True
        async with lock:
            if self.is_finished() or getattr(self, "_transitioning", False):
                if not deferred:
                    try:
                        await asyncio.wait_for(interaction.response.defer(), timeout=15.0)
                    except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                        pass
                return
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                if deferred:
                    await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                else:
                    await asyncio.wait_for(interaction.response.send_message("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            db_prev = self.bot.storage.get_guild_settings(self.guild_id)
            prev_allow = self._displayed_allow_general
            prev_tatsu = self._displayed_tatsu_migration
            target_enabled = not self._displayed_tatsu_migration
            updated = self.bot.storage.set_tatsu_migration_enabled(
                self.guild_id, target_enabled
            )
            self._sync_toggle_button(updated.allow_general_users)
            self._sync_tatsu_toggle_button(updated.tatsu_migration_enabled)
            try:
                if deferred:
                    await asyncio.wait_for(interaction.edit_original_response(
                        embed=build_settings_embed(updated),
                        view=self,
                    ), timeout=15.0)
                else:
                    await asyncio.wait_for(interaction.response.edit_message(
                        embed=build_settings_embed(updated),
                        view=self,
                    ), timeout=15.0)
            except Exception:
                self.bot.storage.set_tatsu_migration_enabled(
                    self.guild_id, db_prev.tatsu_migration_enabled
                )
                self._sync_toggle_button(prev_allow)
                self._sync_tatsu_toggle_button(prev_tatsu)
                raise

    @discord.ui.select(
        placeholder="設定・管理項目を選択してください",
        options=[
            discord.SelectOption(
                label="発信・返信 許可ロール設定",
                emoji="🔐",
                value="proxy_roles",
            ),
            discord.SelectOption(
                label="Bot管理（/admin・/proxy）許可ロール設定",
                emoji="🛡️",
                value="admin_roles",
            ),
            discord.SelectOption(
                label="ステージモデレーターロール設定",
                emoji="🎙️",
                value="stage_mod_roles",
            ),
            discord.SelectOption(
                label="編集・削除ログチャンネル設定",
                emoji="📝",
                value="log_channel",
            ),
            discord.SelectOption(
                label="Bump/Up 通知設定",
                emoji="🔔",
                value="bump_notify",
            ),
            discord.SelectOption(
                label="便乗機能設定",
                emoji="🗣️",
                value="binjou",
            ),
            discord.SelectOption(
                label="ロール付け外し設定",
                emoji="🏷️",
                value="self_roles",
            ),
            discord.SelectOption(
                label="タドコイン獲得例外チャンネル設定",
                emoji="<:tadocoin:1575197619569958942>",
                value="tadocoin_excluded",
            ),
            discord.SelectOption(
                label="コマンド使用チャンネル制限（代理送信以外）",
                emoji="🚫",
                value="fun_command_channels",
            ),
            discord.SelectOption(
                label="ユーザータドコイン上書き設定",
                emoji="💰",
                value="tadocoin_override",
            ),
            discord.SelectOption(
                label="サブスクロール設定",
                emoji="👑",
                value="sub_roles",
            ),
            discord.SelectOption(
                label="IDから送信者を確認（メッセージ照会）",
                emoji="🔍",
                value="lookup",
            ),
            discord.SelectOption(
                label="削除ログを掘る",
                emoji="🗑️",
                value="deleted_logs",
            ),
        ],
        row=0,
    )
    async def menu_select(
        self, interaction: discord.Interaction, select: discord.ui.Select
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False):
            await interaction.response.defer()
            return

        choice = select.values[0]
        if choice == "lookup":
            await interaction.response.send_modal(LookupMessageModal(self.bot))
            return

        if _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        next_embed: discord.Embed | None = None
        next_view: discord.ui.View | None = None
        self._transitioning = True
        try:
            settings = self.bot.storage.get_guild_settings(self.guild_id)
            if choice == "proxy_roles":
                next_embed = build_role_setting_embed(settings, "proxy")
                next_view = RoleSettingView(self.bot, self.guild_id, mode="proxy")
            elif choice == "admin_roles":
                next_embed = build_role_setting_embed(settings, "admin")
                next_view = RoleSettingView(self.bot, self.guild_id, mode="admin")
            elif choice == "stage_mod_roles":
                next_embed = build_role_setting_embed(settings, "stage_mod")
                next_view = RoleSettingView(self.bot, self.guild_id, mode="stage_mod")
            elif choice == "log_channel":
                next_embed = build_log_channel_setting_embed(settings)
                next_view = LogChannelSettingView(self.bot, self.guild_id)
            elif choice == "bump_notify":
                bump_settings = self.bot.storage.get_bump_notify_settings(self.guild_id)
                next_embed = build_bump_notify_setting_embed(self.bot, self.guild_id, bump_settings)
                next_view = BumpNotifySettingView(self.bot, self.guild_id)
            elif choice == "binjou":
                next_embed = build_binjou_settings_embed(settings)
                next_view = BinjouSettingsView(self.bot, self.guild_id)
            elif choice == "self_roles":
                prices = self.bot.storage.get_self_role_purchase_prices(self.guild_id)
                next_embed = build_self_role_setting_embed(settings, prices)
                next_view = SelfRoleSettingView(self.bot, self.guild_id)
            elif choice == "tadocoin_excluded":
                next_embed = build_tadocoin_excluded_embed(settings)
                next_view = TadocoinExcludedChannelView(self.bot, self.guild_id)
            elif choice == "fun_command_channels":
                next_embed = build_fun_command_channels_embed(settings)
                next_view = FunCommandChannelView(self.bot, self.guild_id)
            elif choice == "tadocoin_override":
                next_embed = build_tadocoin_override_embed()
                next_view = TadocoinOverrideView(self.bot, self.guild_id)
            elif choice == "sub_roles":
                next_embed = build_sub_role_plan_embed(self.bot, self.guild_id)
                next_view = SubRolePlanView(self.bot, self.guild_id)
            elif choice == "deleted_logs":
                next_view = DeletedLogsView(self.bot, self.guild_id)
                next_embed = next_view.build_current_embed()
        except Exception:
            self._transitioning = False
            if next_view is not None:
                next_view.stop()
            raise

        if next_embed is not None and next_view is not None:
            try:
                await interaction.response.edit_message(embed=next_embed, view=next_view)
            except Exception:
                self._transitioning = False
                next_view.stop()
                raise
            else:
                self.stop()
        else:
            self._transitioning = False


def build_bump_notify_setting_embed(
    bot: YajuBot, guild_id: int, settings: BumpNotifySettings
) -> discord.Embed:
    """Bump/Up 通知の全設定（チャンネル・ロール・有効/無効・タイマー・Bot ID・予定）用 Embed を生成する。"""
    ch_text = (
        f"<#{settings.channel_id}>"
        if settings.channel_id is not None
        else "未設定（コマンド実行チャンネル）"
    )
    role_text = (
        f"<@&{settings.role_id}>"
        if settings.role_id is not None
        else "未設定（実行者メンション）"
    )
    bump_state = "✅ 有効" if settings.bump_enabled else "⛔ 無効"
    up_state = "✅ 有効" if settings.up_enabled else "⛔ 無効"
    dicoall_state = "✅ 有効" if settings.dicoall_enabled else "⛔ 無効"
    dcafe_state = "✅ 有効" if settings.dcafe_enabled else "⛔ 無効"

    reminders = {r.command_type: r for r in bot.storage.list_bump_reminders(guild_id)}
    next_lines: list[str] = []
    for cmd_type, label in (
        ("bump", "/bump"),
        ("up", "/up"),
        ("dicoall", "Dicoall"),
        ("dcafe", "Dcafe"),
    ):
        rec = reminders.get(cmd_type)
        if rec is not None:
            next_lines.append(f"• {label}: <t:{int(rec.notify_at)}:R> (<#{rec.channel_id}>)")
        else:
            next_lines.append(f"• {label}: 予定なし")

    embed = discord.Embed(
        title="🔔 Bump/Up 通知設定",
        description="DISBOARD・ディス速・Dicoall・Dcafe の通知チャンネル・ロール・タイマー・Bot ID を設定できます。",
        color=discord.Color.green(),
    )
    embed.add_field(name="通知チャンネル", value=ch_text, inline=True)
    embed.add_field(name="メンションロール", value=role_text, inline=True)
    embed.add_field(
        name="DISBOARD (/bump)",
        value=f"{bump_state} / {settings.bump_delay_minutes}分 / Bot: `{settings.bump_bot_id}`",
        inline=False,
    )
    embed.add_field(
        name="ディス速 (/up)",
        value=f"{up_state} / {settings.up_delay_minutes}分 / Bot: `{settings.up_bot_id}`",
        inline=False,
    )
    embed.add_field(
        name="Dicoall (/up)",
        value=f"{dicoall_state} / {settings.dicoall_delay_minutes}分 / Bot: `{settings.dicoall_bot_id}`",
        inline=False,
    )
    embed.add_field(
        name="Dcafe (/up)",
        value=f"{dcafe_state} / {settings.dcafe_delay_minutes}分 / Bot: `{settings.dcafe_bot_id}`",
        inline=False,
    )
    embed.add_field(name="次回通知予定", value="\n".join(next_lines), inline=False)
    return embed


class BumpTimerBotModal(_AdminModal, title="タイマー・Bot ID 設定"):
    """Bump/Up の待機時間（分）および監視対象 Bot ID を設定するモーダル。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        settings: BumpNotifySettings,
        *,
        parent_view: BumpNotifySettingView | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.parent_view = parent_view

        self.bump_delay_input = discord.ui.TextInput(
            label="DISBOARD (/bump) 待機時間（分: 1〜1440）",
            default=str(settings.bump_delay_minutes),
            required=True,
            max_length=4,
        )
        self.up_delay_input = discord.ui.TextInput(
            label="ディス速 (/up) 待機時間（分: 1〜1440）",
            default=str(settings.up_delay_minutes),
            required=True,
            max_length=4,
        )
        self.bump_bot_input = discord.ui.TextInput(
            label="DISBOARD Bot ID",
            default=str(settings.bump_bot_id),
            required=True,
            max_length=20,
        )
        self.up_bot_input = discord.ui.TextInput(
            label="ディス速 Bot ID",
            default=str(settings.up_bot_id),
            required=True,
            max_length=20,
        )
        self.add_item(self.bump_delay_input)
        self.add_item(self.up_delay_input)
        self.add_item(self.bump_bot_input)
        self.add_item(self.up_bot_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return

        try:
            bump_delay = int(self.bump_delay_input.value.strip())
            up_delay = int(self.up_delay_input.value.strip())
            if not (1 <= bump_delay <= 1440 and 1 <= up_delay <= 1440):
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "待機時間は 1〜1440 の整数（分）で指定してください。", ephemeral=True
            )
            return

        max_i64 = (1 << 63) - 1
        raw_bump_bot = self.bump_bot_input.value.strip()
        raw_up_bot = self.up_bot_input.value.strip()
        if not (raw_bump_bot.isdigit() and raw_up_bot.isdigit()):
            await interaction.response.send_message(
                "Bot ID は正の整数で指定してください。", ephemeral=True
            )
            return
        bump_bot_id = int(raw_bump_bot)
        up_bot_id = int(raw_up_bot)
        if not (0 < bump_bot_id <= max_i64 and 0 < up_bot_id <= max_i64):
            await interaction.response.send_message(
                "Bot ID は 64bit 整数範囲内で指定してください。", ephemeral=True
            )
            return

        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id,
                bump_delay_minutes=bump_delay,
                up_delay_minutes=up_delay,
                bump_bot_id=bump_bot_id,
                up_bot_id=up_bot_id,
            )
            if self.parent_view is not None and (
                self.parent_view.is_finished() or getattr(self.parent_view, "_transitioning", False)
            ):
                await asyncio.wait_for(interaction.followup.send(
                    "Bump/Up 設定を更新したゾ（パネルは既に別画面へ遷移済みだゾ）。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            next_view = BumpNotifySettingView(self.bot, self.guild_id)
            try:
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                    view=next_view,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                if self.parent_view is not None:
                    self.parent_view.stop()


class BumpDicoallDcafeModal(_AdminModal, title="Dicoall・Dcafe 設定"):
    """Dicoall/Dcafe の待機時間（分）および監視対象 Bot ID を設定するモーダル。"""

    def __init__(
        self,
        bot: YajuBot,
        guild_id: int,
        settings: BumpNotifySettings,
        *,
        parent_view: BumpNotifySettingView | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.parent_view = parent_view

        self.dicoall_delay_input = discord.ui.TextInput(
            label="Dicoall 待機時間（分: 1〜1440）",
            default=str(settings.dicoall_delay_minutes),
            required=True,
            max_length=4,
        )
        self.dcafe_delay_input = discord.ui.TextInput(
            label="Dcafe 待機時間（分: 1〜1440）",
            default=str(settings.dcafe_delay_minutes),
            required=True,
            max_length=4,
        )
        self.dicoall_bot_input = discord.ui.TextInput(
            label="Dicoall Bot ID",
            default=str(settings.dicoall_bot_id),
            required=True,
            max_length=20,
        )
        self.dcafe_bot_input = discord.ui.TextInput(
            label="Dcafe Bot ID",
            default=str(settings.dcafe_bot_id),
            required=True,
            max_length=20,
        )
        self.add_item(self.dicoall_delay_input)
        self.add_item(self.dcafe_delay_input)
        self.add_item(self.dicoall_bot_input)
        self.add_item(self.dcafe_bot_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return

        try:
            dicoall_delay = int(self.dicoall_delay_input.value.strip())
            dcafe_delay = int(self.dcafe_delay_input.value.strip())
            if not (1 <= dicoall_delay <= 1440 and 1 <= dcafe_delay <= 1440):
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "待機時間は 1〜1440 の整数（分）で指定してください。", ephemeral=True
            )
            return

        max_i64 = (1 << 63) - 1
        raw_dicoall_bot = self.dicoall_bot_input.value.strip()
        raw_dcafe_bot = self.dcafe_bot_input.value.strip()
        if not (raw_dicoall_bot.isdigit() and raw_dcafe_bot.isdigit()):
            await interaction.response.send_message(
                "Bot ID は正の整数で指定してください。", ephemeral=True
            )
            return
        dicoall_bot_id = int(raw_dicoall_bot)
        dcafe_bot_id = int(raw_dcafe_bot)
        if not (0 < dicoall_bot_id <= max_i64 and 0 < dcafe_bot_id <= max_i64):
            await interaction.response.send_message(
                "Bot ID は 64bit 整数範囲内で指定してください。", ephemeral=True
            )
            return

        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id,
                dicoall_delay_minutes=dicoall_delay,
                dcafe_delay_minutes=dcafe_delay,
                dicoall_bot_id=dicoall_bot_id,
                dcafe_bot_id=dcafe_bot_id,
            )
            if self.parent_view is not None and (
                self.parent_view.is_finished() or getattr(self.parent_view, "_transitioning", False)
            ):
                await asyncio.wait_for(interaction.followup.send(
                    "Dicoall/Dcafe 設定を更新したゾ（パネルは既に別画面へ遷移済みだゾ）。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            next_view = BumpNotifySettingView(self.bot, self.guild_id)
            try:
                await asyncio.wait_for(interaction.edit_original_response(
                    embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                    view=next_view,
                ), timeout=15.0)
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
                next_view.stop()
            else:
                if self.parent_view is not None:
                    self.parent_view.stop()


class BumpNotifySettingView(_AdminBaseView):
    """Bump/Up 通知の全設定用サブ画面 View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id

    def _cancel_reminder_if_loaded(self, command_type: str) -> None:
        cog = self.bot.get_cog("BumpNotifyCog")
        if cog is not None and hasattr(cog, "_cancel_reminder"):
            cog._cancel_reminder(self.guild_id, command_type)  # type: ignore[attr-defined]
        else:
            self.bot.storage.delete_bump_reminder(self.guild_id, command_type)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[
            discord.ChannelType.text,
            discord.ChannelType.public_thread,
            discord.ChannelType.private_thread,
        ],
        placeholder="通知を送信するチャンネルを選択（未選択で解除）",
        min_values=0,
        max_values=1,
        row=0,
    )
    async def bump_channel_select(
        self, interaction: discord.Interaction, select: discord.ui.ChannelSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        channel_id = select.values[0].id if select.values else None
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id, channel_id=channel_id
            )
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="通知時にメンションするロールを選択（未選択で解除）",
        min_values=0,
        max_values=1,
        row=1,
    )
    async def bump_role_select(
        self, interaction: discord.Interaction, select: discord.ui.RoleSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        selected_role = select.values[0] if select.values else None
        if selected_role is not None and selected_role.is_default():
            await interaction.response.send_message(
                "`@everyone` ロールは通知ロールに設定できないゾ。", ephemeral=True
            )
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            role_id = selected_role.id if selected_role is not None else None
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id, role_id=role_id
            )
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(label="Bump 通知 ON/OFF", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_bump_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            current = self.bot.storage.get_bump_notify_settings(self.guild_id)
            next_enabled = not current.bump_enabled
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id, bump_enabled=next_enabled
            )
            if not next_enabled:
                self._cancel_reminder_if_loaded("bump")
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(label="Up 通知 ON/OFF", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_up_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            current = self.bot.storage.get_bump_notify_settings(self.guild_id)
            next_enabled = not current.up_enabled
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id, up_enabled=next_enabled
            )
            if not next_enabled:
                self._cancel_reminder_if_loaded("up")
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(label="Dicoall ON/OFF", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_dicoall_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            current = self.bot.storage.get_bump_notify_settings(self.guild_id)
            next_enabled = not current.dicoall_enabled
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id, dicoall_enabled=next_enabled
            )
            if not next_enabled:
                self._cancel_reminder_if_loaded("dicoall")
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(label="Dcafe ON/OFF", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_dcafe_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            current = self.bot.storage.get_bump_notify_settings(self.guild_id)
            next_enabled = not current.dcafe_enabled
            settings = self.bot.storage.update_bump_notify_settings(
                self.guild_id, dcafe_enabled=next_enabled
            )
            if not next_enabled:
                self._cancel_reminder_if_loaded("dcafe")
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(label="Bump/Up 設定", style=discord.ButtonStyle.secondary, row=3)
    async def timer_bot_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        settings = self.bot.storage.get_bump_notify_settings(self.guild_id)
        await interaction.response.send_modal(
            BumpTimerBotModal(self.bot, self.guild_id, settings, parent_view=self)
        )

    @discord.ui.button(label="Dicoall/Dcafe 設定", style=discord.ButtonStyle.secondary, row=3)
    async def dicoall_dcafe_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        settings = self.bot.storage.get_bump_notify_settings(self.guild_id)
        await interaction.response.send_modal(
            BumpDicoallDcafeModal(self.bot, self.guild_id, settings, parent_view=self)
        )

    @discord.ui.button(label="通知予定をクリア", style=discord.ButtonStyle.danger, row=3)
    async def clear_reminders_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            for cmd_type in ("bump", "up", "dicoall", "dcafe"):
                self._cancel_reminder_if_loaded(cmd_type)
            settings = self.bot.storage.get_bump_notify_settings(self.guild_id)
            await asyncio.wait_for(interaction.edit_original_response(
                embed=build_bump_notify_setting_embed(self.bot, self.guild_id, settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(label="◀ パネルに戻る", style=discord.ButtonStyle.primary, row=3)
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


def build_binjou_settings_embed(settings: GuildSettings) -> discord.Embed:
    """便乗機能設定の現在値を表示する Embed を生成する。"""
    empty_label = (
        "未設定（全チャンネルで発動します）"
        if settings.binjou_channels_inverted
        else "未設定（どのチャンネルでも発動しません）"
    )
    channels_text = _format_id_mentions(
        settings.binjou_channel_ids,
        "channel",
        empty_label,
    )
    mode_label = (
        "ON（選択チャンネル**以外**で有効）"
        if settings.binjou_channels_inverted
        else "OFF（選択チャンネルで有効）"
    )
    embed = discord.Embed(
        title="🗣️ 便乗機能設定",
        description=(
            "便乗ボットの仮再現機能の設定をするゾ。腹減ったなぁ～\n"
            "選択メニューは25件ずつ追加・削除できます。全件解除ボタンで設定を空にできます。"
        ),
        color=discord.Color.blue(),
    )
    embed.add_field(name="対象チャンネル", value=channels_text, inline=False)
    embed.add_field(name="反転モード", value=mode_label, inline=False)
    embed.add_field(
        name="発動確率",
        value=f"**{settings.binjou_probability:.1f}%**",
        inline=False,
    )
    return embed


class BinjouProbabilityModal(_AdminModal, title="便乗発動確率の設定"):
    """便乗機能の発動確率（0〜100%）を入力するモーダル。"""

    probability_input: discord.ui.TextInput = discord.ui.TextInput(
        label="発動確率（0〜100 の数値 / %）",
        placeholder="例: 5 または 12.5",
        required=True,
        max_length=10,
    )

    def __init__(self, bot: YajuBot, guild_id: int, parent_view: BinjouSettingsView) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        raw = self.probability_input.value.strip().rstrip("%")
        try:
            prob = float(raw)
        except ValueError:
            await interaction.response.send_message(
                "0〜100 の数値を入力してくれよな～頼むよ～", ephemeral=True
            )
            return
        if not (0.0 <= prob <= 100.0):
            await interaction.response.send_message(
                "確率は 0 〜 100 の範囲で指定してくれよな～", ephemeral=True
            )
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            settings = self.bot.storage.set_binjou_probability(self.guild_id, prob)
            if self.parent_view.is_finished() or getattr(self.parent_view, "_transitioning", False):
                await asyncio.wait_for(interaction.followup.send(
                    f"便乗確率を **{prob:g}%** に更新したゾ（パネルは既に別画面へ遷移済みだゾ）。",
                    ephemeral=True,
                ), timeout=15.0)
                return
            await asyncio.wait_for(interaction.edit_original_response(
                content=None,
                embed=build_binjou_settings_embed(settings),
                view=self.parent_view,
            ), timeout=15.0)


class BinjouSettingsView(_AdminBaseView):
    """便乗機能のチャンネル・確率設定 View。"""

    def __init__(self, bot: YajuBot, guild_id: int) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.remove_selected = False

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[
            discord.ChannelType.text,
            discord.ChannelType.public_thread,
            discord.ChannelType.private_thread,
        ],
        placeholder="便乗を有効にするチャンネルを選択",
        min_values=0,
        max_values=25,
        row=0,
    )
    async def binjou_channel_select(
        self, interaction: discord.Interaction, select: discord.ui.ChannelSelect
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        remove_mode = self.remove_selected
        selected_ids = [channel.id for channel in select.values]
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            current_ids = self.bot.storage.get_guild_settings(
                self.guild_id
            ).binjou_channel_ids
            channel_ids = _merge_selected_ids(
                current_ids,
                selected_ids,
                remove=remove_mode,
            )
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.set_binjou_channels(self.guild_id, channel_ids)
            await asyncio.wait_for(interaction.edit_original_response(
                content=None, embed=build_binjou_settings_embed(settings), view=self
            ), timeout=15.0)

    @discord.ui.button(
        label="確率を設定", emoji="🎲", style=discord.ButtonStyle.primary, row=1
    )
    async def set_probability_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.send_modal(
            BinjouProbabilityModal(self.bot, self.guild_id, self)
        )

    @discord.ui.button(
        label="選択を追加", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_selection_mode_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        async with _get_admin_guild_lock(self.guild_id):
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            prev_mode = self.remove_selected
            prev_label = button.label
            self.remove_selected = not prev_mode
            button.label = "選択を削除" if self.remove_selected else "選択を追加"
            try:
                current = self.bot.storage.get_guild_settings(self.guild_id)
                await asyncio.wait_for(interaction.response.edit_message(
                    content=None, embed=build_binjou_settings_embed(current), view=self
                ), timeout=15.0)
            except Exception:
                self.remove_selected = prev_mode
                button.label = prev_label
                raise

    @discord.ui.button(label="全件解除", style=discord.ButtonStyle.danger, row=1)
    async def clear_channels_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            settings = self.bot.storage.set_binjou_channels(self.guild_id, [])
            await asyncio.wait_for(interaction.edit_original_response(
                content=None, embed=build_binjou_settings_embed(settings), view=self
            ), timeout=15.0)

    @discord.ui.button(
        label="反転モード切替", emoji="🔄", style=discord.ButtonStyle.secondary, row=1
    )
    async def toggle_invert_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        await interaction.response.defer()
        async with _get_admin_guild_lock(self.guild_id):
            if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
                await asyncio.wait_for(interaction.followup.send("権限がないゾ。", ephemeral=True), timeout=15.0)
                return
            if self.is_finished() or getattr(self, "_transitioning", False):
                return
            current = self.bot.storage.get_guild_settings(self.guild_id)
            settings = self.bot.storage.set_binjou_channels_inverted(
                self.guild_id, not current.binjou_channels_inverted
            )
            mode_text = (
                "ON（選択チャンネル**以外**で有効）"
                if settings.binjou_channels_inverted
                else "OFF（選択チャンネルで有効）"
            )
            await asyncio.wait_for(interaction.edit_original_response(
                content=f"🔄 反転モード: **{mode_text}**",
                embed=build_binjou_settings_embed(settings),
                view=self,
            ), timeout=15.0)

    @discord.ui.button(
        label="◀ パネルに戻る", style=discord.ButtonStyle.secondary, row=1
    )
    async def back_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not can_manage_bot(interaction.user, self.bot.storage, self.guild_id):
            await interaction.response.send_message("権限がないゾ。", ephemeral=True)
            return
        if self.is_finished() or getattr(self, "_transitioning", False) or _get_admin_guild_lock(self.guild_id).locked():
            await interaction.response.defer()
            return
        settings = self.bot.storage.get_guild_settings(self.guild_id)
        next_view = AdminPanelView(self.bot, self.guild_id)
        self._transitioning = True
        try:
            await interaction.response.edit_message(
                content=None,
                embed=build_settings_embed(settings),
                view=next_view,
            )
        except (discord.NotFound, discord.HTTPException, aiohttp.ClientError, discord.RateLimited, TimeoutError):
            self._transitioning = False
            next_view.stop()
        except Exception:
            self._transitioning = False
            next_view.stop()
            raise
        else:
            self.stop()


@app_commands.guild_only()
class AdminCog(commands.GroupCog, group_name="admin"):
    """管理者向けのロール設定・暗号化ログ確認コマンド群。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot

    async def _ensure_admin(self, interaction: discord.Interaction) -> bool:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できるゾ。", ephemeral=True
            )
            return False
        if not can_manage_bot(interaction.user, self.bot.storage, guild.id):
            await interaction.response.send_message(
                "このコマンドは管理者または許可された管理ロールのみ実行できるゾ。",
                ephemeral=True,
            )
            return False
        return True

    @app_commands.command(
        name="panel",
        description="設定用パネル。多分管理者専用だと思うんですけど（名推理）",
    )
    async def admin_panel(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_admin(interaction):
            return
        assert interaction.guild is not None
        settings = self.bot.storage.get_guild_settings(interaction.guild.id)
        view = AdminPanelView(self.bot, interaction.guild.id)
        await interaction.response.send_message(
            embed=build_settings_embed(settings), view=view, ephemeral=True
        )


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(AdminCog(bot))
