"""ボット経由（Webhook）のメッセージ代替送信システムを提供する Cog。"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import weakref
from datetime import datetime, timezone
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.ratelimit import (
    extract_retry_after,
    format_ratelimit_message,
    is_ratelimited_error,
    retry_on_ratelimit,
    safe_discord_call,
)
from yajubot.storage import (
    JST,
    OWNER_USER_ID,
    ProxyMessageRecord,
    ProxyStorage,
    get_owner_user_id,
    is_user_allowed_in_guild,
)

logger = logging.getLogger(__name__)

WEBHOOK_NAME = "yajubot-proxy"
LAUNCHER_CUSTOM_ID = "proxy:open_modal"
LAUNCHER_THROTTLE_SECONDS = 5.0
PROXY_USER_COOLDOWN_SECONDS = 2.0
AUTOCOMPLETE_CACHE_TTL_SECONDS = 4.0
MAX_CACHE_ENTRIES = 5000
DISCORD_MESSAGE_MAX_LENGTH = 2000
MAX_MEDIA_SIZE_BYTES = 10 * 1024 * 1024
# VM 月間 100GB 制限のうち、デプロイ・通常通信・コンソール用に 20GB を確保し、
# 残り 80GB を 31 日で割った値を 1 日のメディア中継クォーター（約 2.58GB/日）とする。
DAILY_MEDIA_QUOTA_BYTES = (80 * 1024 * 1024 * 1024) // 31
ALLOWED_MEDIA_CONTENT_PREFIXES = ("image/", "video/", "audio/")
BLOCKED_MEDIA_CONTENT_TYPES = (
    "image/svg+xml",
)
ALLOWED_TEXT_CONTENT_TYPES = (
    "text/plain",
    "text/csv",
    "text/markdown",
    "text/tab-separated-values",
)
ALLOWED_MEDIA_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".tiff",
    ".avif",
    ".mp4",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".mp3",
    ".wav",
    ".ogg",
    ".flac",
    ".m4a",
    ".aac",
    ".txt",
    ".md",
    ".csv",
    ".log",
)
BLOCKED_MEDIA_EXTENSIONS = (
    ".zip",
    ".7z",
    ".rar",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".tgz",
    ".bat",
    ".cmd",
    ".exe",
    ".msi",
    ".ps1",
    ".sh",
    ".vbs",
    ".js",
    ".mjs",
    ".cjs",
    ".jar",
    ".dll",
    ".scr",
    ".com",
    ".pif",
    ".hta",
    ".apk",
    ".dmg",
    ".pkg",
    ".deb",
    ".rpm",
    ".py",
    ".rb",
    ".pl",
    ".php",
    ".html",
    ".htm",
    ".svg",
    ".lnk",
    ".iso",
    ".img",
    ".docm",
    ".xlsm",
    ".pptm",
    ".wsf",
    ".vbe",
    ".jse",
    ".reg",
)

# 既存のカスタム絵文字 (<:name:id> や <a:name:id>) またはショートコード (:name:) をマッチング
EMOJI_TOKEN_PATTERN = re.compile(r"(<a?:[a-zA-Z0-9_]+:\d+>)|:([a-zA-Z0-9_]+):")

REPLY1_EMOJI = "<:reply1:1574689082640961567>"
REPLY2_EMOJI = "<:reply2:1574689100873732237>"


class ProxyError(RuntimeError):
    """代替送信処理におけるユーザーへ通知可能なエラー。"""

    def __init__(self, message: str, *, restore_pending: bool = True) -> None:
        super().__init__(message)
        self.restore_pending = restore_pending


def build_launcher_embed() -> discord.Embed:
    """送信開始ボタン付きの待機メッセージ用 Embed を生成する。"""
    return discord.Embed(
        title="メッセージ送信したりしなかったりしろ",
        description=(
            "下の **「ほらいくどー」** ボタンから入力すると"
            "代わりにボットがメッセージを送信するゾ"
        ),
        color=discord.Color.blurple(),
    )


def expand_custom_emojis(content: str, emoji_map: dict[str, str]) -> str:
    """メッセージ本文中の `:emoji_name:` ショートコードを `<:name:id>` 等のカスタム絵文字構文へ置換する。

    すでに `<:name:id>` や `<a:name:id>` になっている部分はそのまま保持し、
    登録されている絵文字名に一致するもののみ展開する。
    """
    if not content or not emoji_map:
        return content

    def _repl(match: re.Match[str]) -> str:
        # すでにカスタム絵文字構文になっている場合はそのまま
        if match.group(1):
            return match.group(1)
        name = match.group(2)
        return emoji_map.get(name, match.group(0))

    return EMOJI_TOKEN_PATTERN.sub(_repl, content)


# 返信1行目のヘッダーパターン（削除検知および編集時のヘッダー保持用）
REPLY_HEADER_PATTERN = re.compile(
    r"(?P<emojis>(?:<:reply1:1574689082640961567>|:reply1:)(?:<:reply2:1574689100873732237>|:reply2:))"
    r"(?P<summary>(?:@|<@!?\d+>).*?\s*:\s*\[(?:\\.|[^\]\\])*?\])"
    r"(?P<link>\((?P<url>https://discord\.com/channels/\d+/\d+/(?P<msg_id>\d+))\))?"
)
DELETED_REPLY_HEADER_PATTERN = re.compile(
    r"^(?:<:reply1:1574689082640961567>|:reply1:)(?:<:reply2:1574689100873732237>|:reply2:)削除されたメッセージ$"
)


def is_reply_header_line(line: str) -> bool:
    """1行目が返信ヘッダー（通常または削除済み表記）であるか判定する。"""
    return bool(
        REPLY_HEADER_PATTERN.match(line) or DELETED_REPLY_HEADER_PATTERN.match(line)
    )


def strip_reply_header(text: str) -> str:
    """返信メッセージの場合、1行目の返信ヘッダー部分を取り除いて本文（2行目以降）を返す。"""
    if not text:
        return ""
    lines = text.split("\n")
    if len(lines) > 1 and is_reply_header_line(lines[0]):
        return "\n".join(lines[1:]).strip()
    return text.strip()


def extract_reply_header(text: str) -> str | None:
    """メッセージ本文から1行目の返信ヘッダー（存在する場合）を取得する。"""
    if not text:
        return None
    lines = text.split("\n")
    if lines and is_reply_header_line(lines[0]):
        return lines[0]
    return None


def mark_reply_header_as_deleted(
    text: str, deleted_message_id: int | None = None
) -> tuple[str, bool]:
    """返信ヘッダー内の「@ユーザー名 :[内容]」を「削除されたメッセージ」に置換する。

    deleted_message_id が指定されている場合、一致したメッセージ ID 宛てのヘッダーのみ置換する。
    置換が行われた場合は (新テキスト, True) を返す。
    """
    if not text:
        return text, False
    lines = text.split("\n")
    if not lines:
        return text, False
    first_line = lines[0]
    m = REPLY_HEADER_PATTERN.search(first_line)
    if not m:
        return text, False
    if deleted_message_id is not None:
        raw_msg_id = m.group("msg_id")
        if raw_msg_id is not None and int(raw_msg_id) != deleted_message_id:
            return text, False
    new_first_line = REPLY_HEADER_PATTERN.sub(r"\g<emojis>削除されたメッセージ", first_line)
    lines[0] = new_first_line
    return "\n".join(lines), True


# ゼロ幅文字を用いた不可視ユーザー ID エンコーディング（メッセージ本文に埋め込み）
ZW_0 = "\u200b"
ZW_1 = "\u200c"
ZW_WRAP = "\u200d"
INVISIBLE_META_PATTERN = re.compile(f"{ZW_WRAP}[{ZW_0}{ZW_1}]+{ZW_WRAP}")


def strip_invisible_meta(text: str) -> str:
    """テキストから不可視ゼロ幅メタデータを除去する。"""
    if not text:
        return ""
    while True:
        cleaned = INVISIBLE_META_PATTERN.sub("", text)
        if cleaned == text:
            return cleaned
        text = cleaned


def extract_editable_content(raw_content: str) -> str:
    """編集用ポップアップのテキストフィールドに初期入力する本文を抽出する。

    不可視メタデータおよび返信ヘッダー（存在する場合）を取り除いた純粋な本文を返す。
    """
    cleaned = strip_invisible_meta(raw_content)
    lines = cleaned.split("\n")
    if len(lines) > 1 and is_reply_header_line(lines[0]):
        return "\n".join(lines[1:]).strip()
    elif len(lines) == 1 and is_reply_header_line(lines[0]):
        return ""
    return cleaned.strip()


def encode_proxy_author_id(author_id: int) -> str:
    """ユーザー ID を不可視のゼロ幅文字列にエンコードする。"""
    bin_str = bin(author_id)[2:]
    encoded = "".join(ZW_1 if b == "1" else ZW_0 for b in bin_str)
    return f"{ZW_WRAP}{encoded}{ZW_WRAP}"


def decode_proxy_author_id(text: str) -> int | None:
    """テキスト末尾に埋め込まれた不可視ゼロ幅文字から送信者ユーザー ID を復元する。

    ユーザー入力への偽装対策として、テキスト中に複数含まれる場合は最後のブロックを採用する。
    """
    if not text:
        return None
    matches = re.findall(f"{ZW_WRAP}([{ZW_0}{ZW_1}]+){ZW_WRAP}", text)
    if not matches:
        return None
    bin_str = "".join("1" if c == ZW_1 else "0" for c in matches[-1])
    try:
        return int(bin_str, 2)
    except ValueError:
        return None


def can_manage_bot(
    user: discord.abc.User,
    storage: ProxyStorage | None,
    guild_id: int | None,
) -> bool:
    """Bot の管理設定変更（/admin）やパネル設置（/proxy）が許可されているか判定する。

    1. 例外アカウント（OWNER_USER_ID）は常に許可
    2. サーバーの管理者権限（Administrator）保持者は許可
    3. /admin で管理ロールが設定されている場合、そのロール保持者を許可
    """
    if getattr(user, "id", None) == get_owner_user_id():
        return True
    perms = getattr(user, "guild_permissions", None)
    if isinstance(perms, discord.Permissions) and perms.administrator:
        return True
    if storage is not None and guild_id is not None:
        settings = storage.get_guild_settings(guild_id)
        if settings.admin_role_ids:
            user_roles = getattr(user, "roles", None)
            if user_roles:
                user_role_ids = {r.id for r in user_roles}
                if user_role_ids & set(settings.admin_role_ids):
                    return True
    return False


def can_use_proxy(
    user: discord.abc.User,
    storage: ProxyStorage | None,
    guild_id: int | None,
) -> bool:
    """プロキシ発信（/say・ほらいくどー・返信）が許可されているか判定する。

    1. 管理権限保持者（例外アカウント・サーバー管理者・管理ロール）は常に許可
    2. /admin で発信許可ロールが設定されている場合、そのロール保持者のみ許可
    3. 未設定時は一般メンバーには許可しない
    """
    if can_manage_bot(user, storage, guild_id):
        return True
    if not is_user_allowed_in_guild(user, storage, guild_id):
        return False
    if storage is not None and guild_id is not None:
        settings = storage.get_guild_settings(guild_id)
        if not settings.proxy_role_ids:
            return False
        user_roles = getattr(user, "roles", None)
        if user_roles:
            user_role_ids = {r.id for r in user_roles}
            return bool(user_role_ids & set(settings.proxy_role_ids))
    return False


def extract_proxy_author_id(
    message: discord.Message,
    *,
    storage: ProxyStorage | None = None,
    allowed_webhook_ids: set[int] | None = None,
) -> int | None:
    """メッセージがプロキシ送信（Webhook）されたものである場合、送信者ユーザー ID を抽出する。

    1. DB（暗号化ログストア）のメッセージ ID 照合（偽装不可の正情報）
    2. Webhook メッセージ本文末尾に埋め込まれた不可視ゼロ幅文字（DB未登録の過去メッセージ用）
    3. 旧仕様の削除ボタンコンポーネントの custom_id (proxy:delete:<id>)
    の順で判定する。
    """
    # 1. DB からの確実な照合（偽装不可能）
    if storage is not None and isinstance(getattr(message, "id", None), int):
        db_author_id = storage.get_proxy_author_id(message.id)
        if db_author_id is not None:
            return db_author_id

    # 2. 不可視文字からの復元（一般ユーザーおよび外部 Webhook による偽装を防止）
    webhook_id = getattr(message, "webhook_id", None)
    raw_content = getattr(message, "content", "")
    if (
        webhook_id is not None
        and isinstance(raw_content, str)
        and (allowed_webhook_ids is None or webhook_id in allowed_webhook_ids)
    ):
        decoded_id = decode_proxy_author_id(raw_content)
        if decoded_id is not None:
            return decoded_id

    # 3. 旧仕様のコンポーネント (proxy:delete:<author_id>) からのフォールバック
    if hasattr(message, "components") and (
        allowed_webhook_ids is None
        or (webhook_id is not None and webhook_id in allowed_webhook_ids)
    ):
        for row in getattr(message, "components", []):
            for child in getattr(row, "children", []):
                custom_id = getattr(child, "custom_id", None)
                if custom_id and isinstance(custom_id, str):
                    m = re.match(r"^proxy:delete:(?P<author_id>\d+)$", custom_id)
                    if m:
                        return int(m.group("author_id"))
    return None


_RAW_URL_OR_WRAPPED_PATTERN = re.compile(
    r"""<https?://(?:(?!https?://)[^\s<>)\]"'|])+>|(https?://(?:(?!https?://)[^\s<>)\]"'|])+)""",
    re.IGNORECASE,
)


def _wrap_urls_to_suppress_embeds(text: str) -> str:
    """既に <> で囲まれた URL を除き、ラベル部・タイトル部を含む全ての生 URL を <...> で囲んで展開を抑止する。"""
    if not text or "http" not in text.lower():
        return text

    def _replace(match: re.Match[str]) -> str:
        if match.group(1):
            return f"<{match.group(1)}>"
        pos = match.start()
        backslashes = 0
        while pos > 0 and text[pos - 1] == "\\":
            backslashes += 1
            pos -= 1
        if backslashes % 2 == 1:
            return f"<{match.group(0)}>"
        return match.group(0)

    return _RAW_URL_OR_WRAPPED_PATTERN.sub(_replace, text)


def _resolve_channel_member(channel: Any, user: discord.abc.User) -> discord.Member | None:
    if isinstance(user, discord.Member):
        return user
    guild = getattr(channel, "guild", None)
    user_id = getattr(user, "id", None)
    if isinstance(guild, discord.Guild) and isinstance(user_id, int):
        resolved = guild.get_member(user_id)
        if isinstance(resolved, discord.Member):
            return resolved
    return None


def _should_suppress_embeds(channel: Any, user: discord.abc.User) -> bool:
    """実行ユーザーに embed_links 権限がない場合は True（URL 自動展開を抑止）を返す。"""
    member = _resolve_channel_member(channel, user)
    if member is None or not hasattr(channel, "permissions_for"):
        return False
    perms = channel.permissions_for(member)
    if isinstance(perms, discord.Permissions):
        return not perms.embed_links
    return False


def ensure_channel_send_permission(
    channel: Any,
    user: discord.abc.User,
    *,
    require_attach_files: bool = False,
) -> None:
    """実行ユーザーが対象チャンネルでメッセージ送信（および必要に応じファイル添付）権限を持つか検証する。"""
    member = _resolve_channel_member(channel, user)
    if member is None or not hasattr(channel, "permissions_for"):
        raise ProxyError("このチャンネルの送信権限を確認できなかったゾ。")
    perms = channel.permissions_for(member)
    if not isinstance(perms, discord.Permissions):
        raise ProxyError("このチャンネルの送信権限を確認できなかったゾ。")
    if not perms.view_channel:
        raise ProxyError("このチャンネルを閲覧・送信する権限がないゾ。")
    if isinstance(channel, discord.Thread):
        if not perms.send_messages_in_threads:
            raise ProxyError("このスレッドでメッセージを送信する権限がないゾ。")
        if getattr(channel, "locked", False) and not perms.manage_threads:
            raise ProxyError("このスレッドはロックされているため送信できないゾ。")
    elif not perms.send_messages:
        raise ProxyError("このチャンネルでメッセージを送信する権限がないゾ。")
    if require_attach_files and not perms.attach_files:
        raise ProxyError("このチャンネルでファイルを添付する権限がないゾ。")


_MARKDOWN_LINK_PATTERN = re.compile(
    r"\[(?P<label>(?:\\.|[^\]\\])*?)\]\(\s*<?(?P<url>https?://(?:[^\s<>()]|\([^\s<>()]*\))*)>?(?:\s+\"[^\"]*\")?\s*\)",
    re.IGNORECASE,
)
_DISCORD_MESSAGE_LINK_PATTERN = re.compile(
    r"<https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(?:\d+|@me)/\d+/\d+(?:[/?#][^\s<>()、。]*)?>"
    r"|https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(?:\d+|@me)/\d+/\d+(?:[/?#][^\s<>()、。]*)?",
    re.IGNORECASE,
)
_GENERIC_URL_PATTERN = re.compile(
    r"<https?://[^\s<>()]+>|https?://[^\s<>()、。]+",
    re.IGNORECASE,
)


def _sanitize_reply_preview_links(text: str) -> str:
    """返信ヘッダーのラベル内で Discord のマスク付きリンク表示を壊す要素を無害化する。

    - Markdown リンク `[文字](https://...)` は表示テキストのみ残す（空ラベル時はフォールバック）
    - Discord メッセージリンクは「メッセージリンク」に置換する
    - その他の生 URL は「リンク」に置換する
    """
    if not text or ("http" not in text.lower() and "](" not in text):
        return text

    def _replace_md_link(match: re.Match[str]) -> str:
        label = match.group("label").strip()
        if label:
            return label
        url = match.group("url")
        if _DISCORD_MESSAGE_LINK_PATTERN.fullmatch(url):
            return "メッセージリンク"
        return "リンク"

    sanitized = _MARKDOWN_LINK_PATTERN.sub(_replace_md_link, text)
    sanitized = _DISCORD_MESSAGE_LINK_PATTERN.sub("メッセージリンク", sanitized)
    sanitized = _GENERIC_URL_PATTERN.sub("リンク", sanitized)
    return sanitized


def format_reply_header(
    target_message: discord.Message,
    cached_content: str | None = None,
    *,
    storage: ProxyStorage | None = None,
) -> str:
    """返信先メッセージの情報を基に、指定フォーマットの返信ヘッダーテキストを生成する。

    形式:
    <:reply1:1571547845683712101><:reply2:1571547847264829490>@返信先ユーザー :[クランプした内容](メッセージリンク)
    ※ Webhook メッセージへの返信の場合、Webhook 自身ではなく元の送信者ユーザーにメンションする。
    ※ 添付ファイルがある場合は内容部分を「添付ファイル」とする。
    ※ 返信先が返信メッセージの場合は1行目のヘッダーを除外して本文を読み込む。
    """
    author = target_message.author

    # Webhookメッセージへの返信の場合、DBまたは自Botのキャッシュ済みWebhookに限定して送信者ユーザーIDを取得
    ch = getattr(target_message, "channel", None)
    parent_ch_id = getattr(ch, "parent_id", None) or getattr(ch, "id", None)
    cached_wh = _PROXY_WEBHOOK_CACHE.get(parent_ch_id) if parent_ch_id is not None else None
    known_wh_ids = {cached_wh.id} if cached_wh is not None else set()
    proxy_author_id = extract_proxy_author_id(
        target_message, storage=storage, allowed_webhook_ids=known_wh_ids
    )
    if proxy_author_id is not None:
        author_mention = f"<@{proxy_author_id}>"
    else:
        author_mention = getattr(author, "mention", f"@{getattr(author, 'display_name', 'user')}")

    # 添付ファイルが実際に存在する場合のみ「添付ファイル」とする
    has_attachments = bool(getattr(target_message, "attachments", None))

    if has_attachments:
        content_text = "添付ファイル"
    else:
        # メッセージ本文（最新の clean_content / content を優先し、取得不可時はキャッシュを使用）
        raw_text = target_message.clean_content or target_message.content or cached_content or ""
        # 返信への返信の場合、1行目の返信ヘッダーを除去して本文から取得
        stripped_text = strip_reply_header(raw_text)
        # 長さ切り詰め前にリンク構文・URLを無害化し、Discord の返信リンク崩れを防ぐ
        sanitized_text = _sanitize_reply_preview_links(stripped_text)
        single_line = " ".join(sanitized_text.split())
        if single_line:
            if len(single_line) > 35:
                content_text = single_line[:32] + "..."
            else:
                content_text = single_line
        else:
            # メッセージ本文が空（埋め込みのみ、またはMessage Content Intent未付与時）
            if getattr(target_message, "embeds", None):
                content_text = "埋め込み"
            else:
                content_text = "メッセージ"

    # Markdown リンク破壊防止（末尾バックスラッシュで閉じ括弧がエスケープされるのを防ぐため先に \ をエスケープ）
    content_text = (
        content_text.replace("\\", r"\\")
        .replace("[", r"\[")
        .replace("]", r"\]")
    )

    return f"{REPLY1_EMOJI}{REPLY2_EMOJI}{author_mention} :[{content_text}]({target_message.jump_url})"


async def resolve_webhook_target(
    channel: discord.abc.Messageable,
) -> tuple[Any, discord.Thread | None]:
    """チャンネルから Webhook 操作対象の親チャンネルとスレッドを解決する。"""
    if isinstance(channel, discord.Thread):
        parent = channel.parent
        if parent is None or not hasattr(parent, "webhooks"):
            raise ProxyError("このスレッドでは Webhook が使えないゾ")
        return parent, channel

    if hasattr(channel, "webhooks"):
        return channel, None

    raise ProxyError("（こ↑こ↓のチャンネル種別では Webhook が使え）ないです")


_PROXY_WEBHOOK_CACHE: dict[int, discord.Webhook] = {}
_PROXY_WEBHOOK_LOCKS: weakref.WeakValueDictionary[int, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _get_proxy_webhook_lock(channel_id: int) -> asyncio.Lock:
    lock = _PROXY_WEBHOOK_LOCKS.get(channel_id)
    if lock is None:
        lock = asyncio.Lock()
        _PROXY_WEBHOOK_LOCKS[channel_id] = lock
    return lock


def _invalidate_proxy_webhook_cache(target_channel: Any) -> None:
    ch_id = getattr(target_channel, "id", None)
    if isinstance(ch_id, int):
        _PROXY_WEBHOOK_CACHE.pop(ch_id, None)


async def get_or_create_proxy_webhook(
    target_channel: Any,
    bot_user_id: int,
) -> discord.Webhook:
    """Bot 自身が所有する（コンポーネント送信可能な）Webhook を取得または作成する。"""
    ch_id = getattr(target_channel, "id", None)
    is_guild_channel = isinstance(ch_id, int) and isinstance(
        target_channel, discord.abc.GuildChannel
    )
    # 実チャンネル（int ID）の場合のみキャッシュとロックを利用
    if is_guild_channel:
        cached = _PROXY_WEBHOOK_CACHE.get(ch_id)
        if cached is not None and getattr(cached, "token", None) is not None:
            return cached

        async with _get_proxy_webhook_lock(ch_id):
            cached = _PROXY_WEBHOOK_CACHE.get(ch_id)
            if cached is not None and getattr(cached, "token", None) is not None:
                return cached
            return await _fetch_or_create_proxy_webhook_unlocked(
                target_channel, bot_user_id, ch_id=ch_id, cacheable=True
            )

    return await _fetch_or_create_proxy_webhook_unlocked(
        target_channel, bot_user_id, ch_id=ch_id, cacheable=False
    )


async def _fetch_or_create_proxy_webhook_unlocked(
    target_channel: Any,
    bot_user_id: int,
    *,
    ch_id: Any,
    cacheable: bool,
) -> discord.Webhook:
    try:
        webhooks = await asyncio.wait_for(target_channel.webhooks(), timeout=20.0)
    except discord.Forbidden as exc:
        raise ProxyError(
            "（Botにウェブフックの管理権限が）ないです。管理者に報告してくれよな～頼むよ～"
        ) from exc

    for webhook in webhooks:
        if (
            webhook.token is not None
            and webhook.user is not None
            and webhook.user.id == bot_user_id
            and webhook.name == WEBHOOK_NAME
        ):
            if cacheable and isinstance(ch_id, int):
                if len(_PROXY_WEBHOOK_CACHE) >= 500:
                    _PROXY_WEBHOOK_CACHE.clear()
                _PROXY_WEBHOOK_CACHE[ch_id] = webhook
            return webhook

    try:
        webhook = await asyncio.wait_for(
            target_channel.create_webhook(
                name=WEBHOOK_NAME,
                reason="メッセージ代替送信システム用",
            ),
            timeout=20.0,
        )
        if cacheable and isinstance(ch_id, int):
            if len(_PROXY_WEBHOOK_CACHE) >= 500:
                _PROXY_WEBHOOK_CACHE.clear()
            _PROXY_WEBHOOK_CACHE[ch_id] = webhook
        return webhook
    except discord.Forbidden as exc:
        raise ProxyError(
            "Bot に「ウェブフックの管理 (Manage Webhooks)」権限がないため、"
            "Webhook を作成できなかったゾ。管理者に報告してくれよな～頼むよ～"
        ) from exc


async def delete_webhook_message(
    target_message: discord.Message,
    bot_user_id: int | None,
    *,
    allow_fallback_delete: bool = True,
) -> None:
    """Webhook 経由（許可時のみ通常削除フォールバック）で対象メッセージを削除する。"""
    if getattr(target_message, "webhook_id", None) is None:
        if not allow_fallback_delete:
            raise ProxyError("このメッセージの削除は許可されていないゾ。")
        await retry_on_ratelimit(
            lambda: target_message.delete(),
            context="proxy.delete_direct",
        )
        return

    if bot_user_id is not None:
        target_channel = None
        try:
            target_channel, thread = await resolve_webhook_target(target_message.channel)
            webhook = await get_or_create_proxy_webhook(target_channel, bot_user_id)
            if thread is not None:
                await retry_on_ratelimit(
                    lambda: webhook.delete_message(target_message.id, thread=thread),
                    context="proxy.delete_webhook_message",
                )
            else:
                await retry_on_ratelimit(
                    lambda: webhook.delete_message(target_message.id),
                    context="proxy.delete_webhook_message",
                )
            return
        except discord.NotFound as exc:
            if getattr(exc, "code", None) == 10015 and target_channel is not None:
                _invalidate_proxy_webhook_cache(target_channel)
                try:
                    webhook = await get_or_create_proxy_webhook(target_channel, bot_user_id)
                    if thread is not None:
                        await retry_on_ratelimit(
                            lambda: webhook.delete_message(target_message.id, thread=thread),
                            context="proxy.delete_webhook_message.retry",
                        )
                    else:
                        await retry_on_ratelimit(
                            lambda: webhook.delete_message(target_message.id),
                            context="proxy.delete_webhook_message.retry",
                        )
                    return
                except (discord.NotFound, ProxyError, discord.Forbidden, discord.RateLimited, discord.HTTPException):
                    if not allow_fallback_delete:
                        raise
            elif not allow_fallback_delete:
                raise
        except (ProxyError, discord.Forbidden, discord.RateLimited, discord.HTTPException):
            if not allow_fallback_delete:
                raise
            # Webhook 削除が失敗した場合は Bot の通常削除へフォールバックする

    if not allow_fallback_delete:
        raise ProxyError("このメッセージの削除は許可されていないゾ。")

    await retry_on_ratelimit(
        lambda: target_message.delete(),
        context="proxy.delete_fallback",
    )


def build_edit_audit_embed(
    *,
    author_id: int,
    channel_id: int,
    message_id: int,
    old_content: str | None,
    new_content: str,
    edited_at: str,
    jump_url: str | None = None,
) -> discord.Embed:
    """ログチャンネル送信用のプロキシメッセージ編集ログ Embed を生成する。"""
    embed = discord.Embed(
        title="✏️ プロキシメッセージ編集ログ",
        color=discord.Color.orange(),
    )
    embed.add_field(name="送信者", value=f"<@{author_id}> (`{author_id}`)", inline=True)
    embed.add_field(name="チャンネル", value=f"<#{channel_id}> (`{channel_id}`)", inline=True)
    embed.add_field(name="編集日時", value=edited_at, inline=True)
    if old_content is not None:
        old_snip = old_content if len(old_content) <= 900 else old_content[:897] + "..."
        embed.add_field(name="編集前", value=old_snip or "(空)", inline=False)
    new_snip = new_content if len(new_content) <= 900 else new_content[:897] + "..."
    embed.add_field(name="編集後", value=new_snip or "(空)", inline=False)
    if jump_url:
        embed.add_field(name="メッセージリンク", value=jump_url, inline=False)
    embed.set_footer(text=f"メッセージ ID: {message_id}")
    return embed


def build_delete_audit_embed(record: ProxyMessageRecord) -> discord.Embed:
    """ログチャンネル送信用のプロキシメッセージ削除ログ Embed を生成する。"""
    embed = discord.Embed(
        title="🗑️ プロキシメッセージ削除ログ",
        color=discord.Color.red(),
    )
    embed.add_field(name="送信者", value=f"<@{record.author_id}> (`{record.author_id}`)", inline=True)
    embed.add_field(name="チャンネル", value=f"<#{record.channel_id}> (`{record.channel_id}`)", inline=True)
    embed.add_field(name="削除日時", value=record.deleted_at or "不明", inline=True)
    embed.add_field(name="元の送信日時", value=record.created_at, inline=True)
    snip = record.content if len(record.content) <= 1000 else record.content[:997] + "..."
    embed.add_field(name="削除された内容", value=snip or "(空)", inline=False)
    embed.set_footer(text=f"メッセージ ID: {record.proxy_msg_id}")
    return embed


async def send_audit_log(
    bot: Any,
    guild_id: int | None,
    embed: discord.Embed,
) -> None:
    """ギルドに設定されたログチャンネルへ監査ログ Embed を送信する。"""
    if guild_id is None:
        return
    storage = getattr(bot, "storage", None)
    if (
        storage is None
        or getattr(storage, "is_closed", False) is True
        or getattr(bot, "_closing", False) is True
        or getattr(bot, "_resetting_storage", False) is True
    ):
        return
    reset_epoch_before = getattr(bot, "_storage_reset_epoch", 0)
    settings = storage.get_guild_settings(guild_id)
    if settings.log_channel_id is None:
        return

    log_channel = bot.get_channel(settings.log_channel_id)
    if log_channel is None:
        try:
            log_channel = await asyncio.wait_for(
                bot.fetch_channel(settings.log_channel_id), timeout=15.0
            )
        except Exception:
            return
    if (
        getattr(storage, "is_closed", False) is True
        or getattr(bot, "_closing", False) is True
        or getattr(bot, "_resetting_storage", False) is True
        or getattr(bot, "_storage_reset_epoch", 0) != reset_epoch_before
    ):
        return
    if log_channel is None or not hasattr(log_channel, "send"):
        return
    log_channel_guild = getattr(log_channel, "guild", None)
    if log_channel_guild is None or getattr(log_channel_guild, "id", None) != guild_id:
        return

    try:
        await asyncio.wait_for(log_channel.send(embed=embed), timeout=15.0)
    except Exception as exc:
        logger.debug("監査ログチャンネルへの送信に失敗しました: %s", exc)


class ConfirmDeleteView(discord.ui.View):
    """送信者本人向けのエフェメラル削除確認ダイアログ。"""

    def __init__(
        self,
        target_message: discord.Message,
        author_id: int,
        prompt_interaction: discord.Interaction | None = None,
    ) -> None:
        super().__init__(timeout=60)
        self.target_message = target_message
        self.author_id = author_id
        self.prompt_interaction = prompt_interaction
        self._handled = False

    async def on_timeout(self) -> None:
        """タイムアウト（60秒放置）時にボタンを無効化してメッセージを更新する。"""
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        try:
            if self.prompt_interaction is not None:
                await self.prompt_interaction.edit_original_response(
                    content="時間切れだゾ。削除ボタンは無効化されたゾ。",
                    view=self,
                )
        except Exception:
            pass

    @discord.ui.button(label="はい、ヨロシクぅ！", style=discord.ButtonStyle.danger)
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if getattr(interaction.client, "_resetting_storage", False) is True:
            await interaction.response.send_message(
                "現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～", ephemeral=True
            )
            return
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
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "あっおい待てい（江戸っ子）、本人以外は削除できないゾ", ephemeral=True
            )
            return
        if self._handled:
            await interaction.response.defer()
            return
        self._handled = True
        self.stop()

        await interaction.response.defer()
        bot_user_id = interaction.client.user.id if interaction.client.user else None

        try:
            storage = getattr(interaction.client, "storage", None)
            is_db_verified = (
                storage is not None
                and isinstance(getattr(self.target_message, "id", None), int)
                and storage.get_proxy_author_id(self.target_message.id) is not None
            )
            is_own_bot_message = (
                bot_user_id is not None
                and getattr(self.target_message.author, "id", None) == bot_user_id
                and getattr(self.target_message, "webhook_id", None) is None
            )
            if is_own_bot_message:
                ch_perms = (
                    interaction.channel.permissions_for(interaction.user)
                    if interaction.channel is not None and isinstance(interaction.user, discord.Member)
                    else None
                )
                if ch_perms is None or not ch_perms.manage_messages:
                    await interaction.edit_original_response(
                        content="メッセージ管理権限がないため削除できないゾ。", view=None
                    )
                    return
                await retry_on_ratelimit(
                    lambda: self.target_message.delete(),
                    context="proxy.delete_direct",
                )
            else:
                # 外部 Webhook へのゼロ幅偽装による任意削除を防ぐため、
                # DB 照合済みまたは Bot 自身の通常メッセージ以外は通常削除フォールバックを禁止する
                await delete_webhook_message(
                    self.target_message,
                    bot_user_id,
                    allow_fallback_delete=is_db_verified,
                )
        except discord.NotFound:
            try:
                await interaction.edit_original_response(
                    content="メッセージはすでに削除されてるゾ。", view=None
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
        except (
            ProxyError,
            discord.Forbidden,
            discord.HTTPException,
            discord.RateLimited,
            aiohttp.ClientError,
            TimeoutError,
        ):
            try:
                await interaction.edit_original_response(
                    content="メッセージの削除ができなかっ...たぁ!（Bot の権限を確認してくれよな～頼むよ～）。",
                    view=None,
                )
            except (discord.NotFound, discord.HTTPException, aiohttp.ClientError):
                pass
        else:
            storage = getattr(interaction.client, "storage", None)
            if storage is not None:
                if storage.mark_proxy_message_deleted(self.target_message.id):
                    rec = storage.get_proxy_message(self.target_message.id)
                    if rec is not None:
                        await send_audit_log(
                            interaction.client,
                            rec.guild_id,
                            build_delete_audit_embed(rec),
                        )
            try:
                await interaction.edit_original_response(
                    content="メッセージを消し飛ばしたゾ", view=None
                )
            except (discord.NotFound, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass
        self.stop()

    @discord.ui.button(label="やっぱやめとく", style=discord.ButtonStyle.secondary)
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "あっおい待てい（江戸っ子）、本人以外はキャンセルできないゾ", ephemeral=True
            )
            return
        if self._handled:
            await interaction.response.defer()
            return
        self._handled = True
        self.stop()
        await interaction.response.edit_message(
            content="キャンセルしたゾ", view=None
        )


class ProxyMessageModal(discord.ui.Modal):
    """代替送信するメッセージ内容を入力するポップアップモーダル。"""

    def __init__(
        self,
        cog: ProxyCog,
        launcher_message: discord.Message | None,
        *,
        is_reply: bool = False,
        reply_label: str | None = None,
        direct_reply_target: tuple[int, str] | None = None,
        expected_pending_target: tuple[int, str] | None = None,
    ) -> None:
        title = "返信メッセージを送信" if is_reply else "メッセージを送信"
        super().__init__(title=title, timeout=300)
        self.cog = cog
        self.launcher_message = launcher_message
        self.is_reply = is_reply
        self.direct_reply_target = direct_reply_target
        self.expected_pending_target = expected_pending_target

        self.mention_select: discord.ui.Label[discord.ui.Select] | None = None
        if is_reply:
            # 返信時のみメンション通知の入切セレクトを表示
            self.mention_select = discord.ui.Label(
                text="返信時のメンション通知",
                component=discord.ui.Select(
                    custom_id="proxy:modal_mention_select",
                    options=[
                        discord.SelectOption(
                            label="メンション通知する",
                            value="true",
                            default=True,
                        ),
                        discord.SelectOption(
                            label="メンション通知しない",
                            value="false",
                        ),
                    ],
                ),
            )
            self.add_item(self.mention_select)

        input_label = "送信するメッセージを書き込み"
        if is_reply and reply_label:
            input_label = reply_label[:45]

        self.message_input: discord.ui.Label[discord.ui.TextInput] = discord.ui.Label(
            text=input_label,
            component=discord.ui.TextInput(
                custom_id="proxy:modal_message_input",
                style=discord.TextStyle.paragraph,
                placeholder="ナニガ・キモチーノ",
                required=True,
                max_length=2000,
            ),
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if getattr(self.cog.bot, "_resetting_storage", False) is True:
            await interaction.response.send_message(
                "現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        # メンション選択値（デフォルト: True）
        mention_author = True
        if self.mention_select is not None:
            try:
                selected_vals = self.mention_select.component.values
                if selected_vals and selected_vals[0] == "false":
                    mention_author = False
            except Exception:
                mention_author = True

        raw_content = self.message_input.component.value or ""
        if not strip_invisible_meta(raw_content).strip():
            await interaction.followup.send(
                "送信するメッセージが空だゾ。何か入力してくれよな～頼むよ～",
                ephemeral=True,
            )
            return

        # ポップアップ経由でも事前にセットされた返信先・直接返信先があれば適用
        channel = interaction.channel
        reply_message: discord.Message | None = None
        reply_content_override: str | None = None
        pending_key: tuple[int, int] | None = None
        pending_data: tuple[int, str] | None = None

        should_repost = (
            self.launcher_message is not None
            or (channel is not None and channel.id in self.cog._latest_launcher_ids)
        )

        try:
            if channel is not None and (
                self.direct_reply_target is not None
                or self.expected_pending_target is not None
                or self.mention_select is not None
            ):
                (
                    reply_message,
                    reply_content_override,
                    pending_key,
                    pending_data,
                ) = await self.cog.resolve_reply_target(
                    channel=channel,
                    user_id=interaction.user.id,
                    user=interaction.user,
                    direct_reply_target=self.direct_reply_target,
                    expected_pending_target=self.expected_pending_target,
                )

            await self.cog.send_proxy_message(
                interaction=interaction,
                content=raw_content,
                clicked_launcher=self.launcher_message,
                repost_launcher=should_repost,
                reply_message=reply_message,
                reply_content_override=reply_content_override,
                mention_author=mention_author,
            )
        except ProxyError as exc:
            if (
                exc.restore_pending
                and pending_key
                and pending_data is not None
                and pending_key not in self.cog._pending_replies
            ):
                self.cog.set_pending_reply(pending_key, pending_data)
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception as exc:
            if is_ratelimited_error(exc):
                if pending_key and pending_data is not None and pending_key not in self.cog._pending_replies:
                    self.cog.set_pending_reply(pending_key, pending_data)
                await interaction.followup.send(format_ratelimit_message(exc), ephemeral=True)
            elif isinstance(exc, (discord.HTTPException, aiohttp.ClientError, TimeoutError)):
                if pending_key and pending_data is not None and pending_key not in self.cog._pending_replies:
                    self.cog.set_pending_reply(pending_key, pending_data)
                logger.warning("エラー！滅！！！！: %s", exc)
                await interaction.followup.send(
                    "送信ダメみたいですね（失敗）ちょっと待ってから送りなおしてくれよな～頼むよ～",
                    ephemeral=True,
                )
            else:
                if pending_key and pending_data is not None and pending_key not in self.cog._pending_replies:
                    self.cog.set_pending_reply(pending_key, pending_data)
                raise exc
        else:
            try:
                await interaction.delete_original_response()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass

    async def on_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        logger.error("ProxyMessageModal 処理中に予期せぬエラーが発生しました。", exc_info=error)
        msg = "処理中にエラーが発生したゾ。ちょっと時間をおいてやり直してくれよな～"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.HTTPException:
            pass


class ProxyEditModal(discord.ui.Modal, title="メッセージを編集"):
    """送信済みプロキシメッセージを編集するモーダル。"""

    def __init__(
        self,
        cog: ProxyCog,
        target_message: discord.Message,
        author_id: int,
        initial_content: str,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.target_message = target_message
        self.author_id = author_id

        self.message_input = discord.ui.TextInput(
            label="編集後のメッセージ",
            style=discord.TextStyle.paragraph,
            default=initial_content[:2000] if initial_content else None,
            placeholder="メッセージを入力してくれよな～頼むよ～" if not initial_content else None,
            required=True,
            max_length=2000,
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if getattr(self.cog.bot, "_resetting_storage", False) is True:
            await interaction.response.send_message(
                "現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        new_content = self.message_input.value or ""
        channel = interaction.channel
        guild = interaction.guild

        if channel is None or guild is None:
            await interaction.followup.send(
                "サーバー内のチャンネルでだけ利用できるからね。そして天は鳴き、大地は震えるだろうね",
                ephemeral=True,
            )
            return

        if interaction.user.id != self.author_id:
            await interaction.followup.send(
                "あっおい待てい（江戸っ子）、本人以外は編集できないゾ",
                ephemeral=True,
            )
            return

        if not can_use_proxy(interaction.user, self.cog.bot.storage, guild.id):
            await interaction.followup.send(
                "この機能を使う権限がないゾ。この機能はロール制限がかかっているゾ。",
                ephemeral=True,
            )
            return

        bot_user = self.cog.bot.user
        if bot_user is None:
            await interaction.followup.send("Bot の初期化ができてないゾ。", ephemeral=True)
            return

        prev_cooldown: tuple[float | None, float] | None = None
        cooldown_applied = False
        try:
            ensure_channel_send_permission(channel, interaction.user)
            suppress_embeds = _should_suppress_embeds(channel, interaction.user)
            prev_cooldown = self.cog._try_reserve_user_cooldown(interaction.user.id)
            cooldown_applied = True
            try:
                # 読み取り系I/Oと本文組み立てはチャンネルロック外で先行実行する
                sanitized_content = strip_invisible_meta(new_content)
                if not sanitized_content.strip():
                    raise ProxyError("編集後のメッセージが空だゾ。何か入力してくれよな～頼むよ～")
                reset_epoch_before = getattr(self.cog.bot, "_storage_reset_epoch", 0)
                emoji_map = await self.cog.get_available_emojis(guild)
                processed_content = expand_custom_emojis(sanitized_content, emoji_map)
                if suppress_embeds:
                    processed_content = _wrap_urls_to_suppress_embeds(processed_content)

                target_channel, thread = await resolve_webhook_target(channel)
                webhook = await get_or_create_proxy_webhook(target_channel, bot_user.id)

                async with self.cog._get_message_lock(self.target_message.id):
                    raw_target_content = getattr(self.target_message, "content", "") or ""
                    if hasattr(channel, "fetch_message"):
                        try:
                            fresh_msg = await asyncio.wait_for(
                                channel.fetch_message(self.target_message.id), timeout=15.0
                            )
                            if isinstance(getattr(fresh_msg, "content", None), str):
                                raw_target_content = fresh_msg.content
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException, aiohttp.ClientError, TimeoutError, TypeError):
                            pass
                    existing_header = extract_reply_header(raw_target_content)

                    if existing_header:
                        final_content = f"{existing_header}\n{processed_content}"
                    else:
                        first_line, sep, rest = processed_content.partition("\n")
                        if is_reply_header_line(first_line):
                            processed_content = f"\u200b{first_line}{sep}{rest}"
                        final_content = processed_content

                    if len(final_content) > DISCORD_MESSAGE_MAX_LENGTH:
                        raise ProxyError(
                            f"文字数制限（{DISCORD_MESSAGE_MAX_LENGTH}文字）を超えているゾ（現在 {len(final_content)} 文字）。"
                            "もう少し短くしてくれよな～頼むよ～"
                        )

                    edit_kwargs: dict[str, Any] = {
                        "message_id": self.target_message.id,
                        "content": final_content,
                        "allowed_mentions": discord.AllowedMentions.none(),
                    }
                    if thread is not None:
                        edit_kwargs["thread"] = thread

                    try:
                        await retry_on_ratelimit(
                            lambda: webhook.edit_message(**edit_kwargs),
                            context="proxy.edit_modal",
                        )
                    except discord.NotFound as exc:
                        if getattr(exc, "code", None) != 10015:
                            raise
                        _invalidate_proxy_webhook_cache(target_channel)
                        webhook = await get_or_create_proxy_webhook(target_channel, bot_user.id)
                        await retry_on_ratelimit(
                            lambda: webhook.edit_message(**edit_kwargs),
                            context="proxy.edit_modal_retry",
                        )

                    storage_reset_occurred = (
                        getattr(self.cog.bot, "_storage_reset_epoch", 0) != reset_epoch_before
                        or getattr(self.cog.bot, "_resetting_storage", False) is True
                    )
                    if not storage_reset_occurred:
                        self.cog._user_cooldowns[interaction.user.id] = time.monotonic()
                        self.cog._trim_dict(self.cog._user_cooldowns, MAX_CACHE_ENTRIES)

                        if self.cog.bot.storage.get_proxy_message(self.target_message.id) is None:
                            self.cog.bot.storage.record_proxy_message(
                                proxy_msg_id=self.target_message.id,
                                guild_id=guild.id,
                                channel_id=channel.id,
                                author_id=self.author_id,
                                content=extract_editable_content(raw_target_content),
                            )
                        old_content, edited_at = self.cog.bot.storage.update_proxy_message_content(
                            self.target_message.id, processed_content
                        )
                    else:
                        old_content = extract_editable_content(raw_target_content)
                        edited_at = datetime.now(timezone.utc).isoformat()
            except Exception:
                if cooldown_applied:
                    self.cog._restore_user_cooldown(interaction.user.id, prev_cooldown)
                raise
            if not storage_reset_occurred:
                await send_audit_log(
                    self.cog.bot,
                    guild.id,
                    build_edit_audit_embed(
                        author_id=self.author_id,
                        channel_id=channel.id,
                        message_id=self.target_message.id,
                        old_content=old_content,
                        new_content=processed_content,
                        edited_at=edited_at,
                        jump_url=getattr(self.target_message, "jump_url", None),
                    ),
                )
            await interaction.followup.send("メッセージを編集したゾ", ephemeral=True)
        except ProxyError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception as exc:
            if is_ratelimited_error(exc):
                await interaction.followup.send(format_ratelimit_message(exc), ephemeral=True)
            elif isinstance(exc, (discord.HTTPException, aiohttp.ClientError, TimeoutError)):
                logger.warning("メッセージ編集に失敗しました: %s", exc)
                await interaction.followup.send(
                    "編集ダメみたいですね（失敗）ちょっと待ってからやり直してくれよな～頼むよ～",
                    ephemeral=True,
                )
            else:
                raise exc

    async def on_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        logger.error("ProxyEditModal 処理中に予期せぬエラーが発生しました。", exc_info=error)
        msg = "編集中にエラーが発生したゾ。ちょっと時間をおいてやり直してくれよな～"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.HTTPException:
            pass


class ReplyActionChoiceView(discord.ui.View):
    """返信コンテキストメニュー実行時に「直接返信」か「返信先に設定」かを選ばせる View。"""

    def __init__(
        self,
        cog: ProxyCog,
        target_message: discord.Message,
        content_preview: str,
        display_author: str,
        prompt_interaction: discord.Interaction | None = None,
    ) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.target_message = target_message
        self.content_preview = content_preview
        self.display_author = display_author
        self.prompt_interaction = prompt_interaction
        self._handled = False

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        try:
            if self.prompt_interaction is not None:
                await self.prompt_interaction.edit_original_response(
                    content="時間切れだゾ。もう一度やり直してくれよな～",
                    view=self,
                )
        except Exception:
            pass

    @discord.ui.button(label="直接返信する", emoji="💬", style=discord.ButtonStyle.primary)
    async def direct_reply_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if getattr(self.cog.bot, "_resetting_storage", False) is True:
            await interaction.response.send_message(
                "現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～", ephemeral=True
            )
            return
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        if self._handled:
            await interaction.response.defer()
            return
        channel_id = interaction.channel.id if interaction.channel else interaction.channel_id
        if channel_id is None:
            return
        self._handled = True
        self.stop()

        reply_label = f"返信先: {self.display_author}"
        modal = ProxyMessageModal(
            cog=self.cog,
            launcher_message=None,
            is_reply=True,
            reply_label=reply_label,
            direct_reply_target=(self.target_message.id, self.content_preview),
        )
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="返信先に設定する", emoji="📌", style=discord.ButtonStyle.secondary)
    async def set_reply_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if getattr(self.cog.bot, "_resetting_storage", False) is True:
            await interaction.response.send_message(
                "現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～", ephemeral=True
            )
            return
        if interaction.guild_id is not None and not is_user_allowed_in_guild(
            interaction.user, self.cog.bot.storage, interaction.guild_id
        ):
            await interaction.response.send_message(
                "現在、管理者のみ Bot を使用できるよう制限されているゾ。",
                ephemeral=True,
            )
            return
        if self._handled:
            await interaction.response.defer()
            return
        channel_id = interaction.channel.id if interaction.channel else interaction.channel_id
        if channel_id is None:
            return
        self._handled = True
        self.stop()
        key = (interaction.user.id, channel_id)
        self.cog.set_pending_reply(key, (self.target_message.id, self.content_preview))

        display_snippet = self.content_preview if self.content_preview else "(添付ファイルなど)"
        if len(display_snippet) > 30:
            display_snippet = display_snippet[:27] + "..."
        await interaction.response.edit_message(
            content=(
                f"返信先をセットしたゾ。オッスお願いしまーす（次回 `/say` または「ほらいくどー」送信時に引用）:\n"
                f"> **{self.display_author}**: {display_snippet}\n"
                f"※ 同じメッセージで再度「返信先にセット」を実行すると解除できるゾ"
            ),
            view=None,
        )


class ProxyLauncherView(discord.ui.View):
    """「ほらいくどー」待機ボタンを持つ永続 View。"""

    def __init__(self, cog: ProxyCog) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="ほらいくどー",
        emoji="✉️",
        style=discord.ButtonStyle.primary,
        custom_id=LAUNCHER_CUSTOM_ID,
    )
    async def open_modal(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if getattr(self.cog.bot, "_resetting_storage", False) is True:
            await interaction.response.send_message(
                "現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～", ephemeral=True
            )
            return
        guild_id = interaction.guild.id if interaction.guild else None
        if not can_use_proxy(interaction.user, self.cog.bot.storage, guild_id):
            await interaction.response.send_message(
                "この機能を使う権限がないゾ。この機能はロール制限がかかっているゾ。",
                ephemeral=True,
            )
            return

        is_reply = False
        reply_label: str | None = None
        pending_data: tuple[int, str] | None = None
        if interaction.channel is not None:
            pending_key = (interaction.user.id, interaction.channel.id)
            pending_data = self.cog._pending_replies.get(pending_key)
            if pending_data is not None:
                is_reply = True
                _, preview = pending_data
                snippet = preview[:20] + "..." if len(preview) > 20 else preview
                reply_label = f"返信中: {snippet}" if snippet else "返信中（返信メッセージを入力）"

        modal = ProxyMessageModal(
            cog=self.cog,
            launcher_message=interaction.message,
            is_reply=is_reply,
            reply_label=reply_label,
            expected_pending_target=pending_data,
        )
        await interaction.response.send_modal(modal)


class ProxyCog(commands.Cog):
    """ボット経由（Webhook）のメッセージ代替送信機能を提供する Cog。"""

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self._channel_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._message_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._latest_launcher_ids: dict[int, int] = dict(
            self.bot.storage.get_all_proxy_launchers()
        )
        # ユーザーごとの返信先記憶: (user_id, channel_id) -> (message_id, cached_content)
        self._pending_replies: dict[tuple[int, int], tuple[int, str]] = {}
        self._app_emojis_cache: dict[str, str] = {}
        self._app_emojis_fetched: bool = False

        # 待機ボタン再送信のスロットリング管理（5秒間隔）
        self._last_launcher_repost_time: dict[int, float] = {}
        self._pending_throttle_tasks: dict[int, asyncio.Task[None]] = {}
        self._has_pending_throttle_request: dict[int, bool] = {}
        self._pending_clicked_launchers: dict[int, dict[int, discord.Message]] = {}

        # ユーザー単位の送信クールダウン管理
        self._user_cooldowns: dict[int, float] = {}
        # 返信先オートコンプリート用チャンネル履歴キャッシュ (TTL 4秒)
        self._autocomplete_cache: dict[int, tuple[float, list[tuple[str, str]]]] = {}
        # プロキシが一度でも使われたチャンネルID（再起動後フォールバックの限定用）
        self._active_proxy_channels: set[int] = set(self._latest_launcher_ids.keys())
        # 1GB RAM 環境向けに /media の同時中継数を制限（OOM 防止）
        self._media_semaphore: asyncio.Semaphore = asyncio.Semaphore(2)
        self._bulk_delete_semaphore: asyncio.Semaphore = asyncio.Semaphore(2)
        # 一括削除処理タスクの参照保持（GC 防止・終了時キャンセル用）
        self._bulk_delete_tasks: set[asyncio.Task[None]] = set()

        self.reply_ctx_menu = app_commands.ContextMenu(
            name="返信先にセット",
            callback=self._context_menu_toggle_reply,
        )
        self.bot.tree.add_command(self.reply_ctx_menu)

        self.delete_ctx_menu = app_commands.ContextMenu(
            name="メッセージを削除",
            callback=self._context_menu_delete_proxy,
        )
        self.bot.tree.add_command(self.delete_ctx_menu)

        self.edit_ctx_menu = app_commands.ContextMenu(
            name="メッセージを編集",
            callback=self._context_menu_edit_proxy,
        )
        app_commands.checks.cooldown(
            1, PROXY_USER_COOLDOWN_SECONDS, key=lambda i: i.user.id
        )(self.edit_ctx_menu)
        self.bot.tree.add_command(self.edit_ctx_menu)

    def _trim_dict(self, target: dict[Any, Any], max_size: int) -> None:
        """メモリ肥大化防止のため、上限超過時に古いエントリから削除する。"""
        while len(target) > max_size:
            oldest_key = next(iter(target))
            del target[oldest_key]

    def set_pending_reply(
        self, key: tuple[int, int], value: tuple[int, str]
    ) -> None:
        """返信先をメモリ上限付きで保存する。"""
        if key in self._pending_replies:
            del self._pending_replies[key]
        self._pending_replies[key] = value
        self._trim_dict(self._pending_replies, MAX_CACHE_ENTRIES)

    def _get_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._channel_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._channel_locks[channel_id] = lock
        return lock

    def _get_message_lock(self, message_id: int) -> asyncio.Lock:
        lock = self._message_locks.get(message_id)
        if lock is None:
            lock = asyncio.Lock()
            self._message_locks[message_id] = lock
        return lock

    async def get_available_emojis(self, guild: discord.Guild | None) -> dict[str, str]:
        """実行サーバーのカスタム絵文字およびアプリ絵文字の {名前: '<:name:id>'} マップを取得する。"""
        emoji_map: dict[str, str] = {}

        # 1. 実行サーバーのカスタム絵文字
        if guild is not None:
            for emoji in guild.emojis:
                tag = f"<a:{emoji.name}:{emoji.id}>" if emoji.animated else f"<:{emoji.name}:{emoji.id}>"
                emoji_map[emoji.name] = tag

        # 2. ボットのアプリ絵文字（キャッシュ）
        if not self._app_emojis_fetched:
            try:
                app_emojis = await asyncio.wait_for(
                    self.bot.fetch_application_emojis(), timeout=15.0
                )
                for emoji in app_emojis:
                    tag = f"<a:{emoji.name}:{emoji.id}>" if emoji.animated else f"<:{emoji.name}:{emoji.id}>"
                    self._app_emojis_cache[emoji.name] = tag
                self._app_emojis_fetched = True
            except Exception:
                pass

        for name, tag in self._app_emojis_cache.items():
            emoji_map.setdefault(name, tag)

        return emoji_map

    async def cog_load(self) -> None:
        self.bot.add_view(ProxyLauncherView(self))

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.reply_ctx_menu.name, type=self.reply_ctx_menu.type)
        self.bot.tree.remove_command(self.delete_ctx_menu.name, type=self.delete_ctx_menu.type)
        self.bot.tree.remove_command(self.edit_ctx_menu.name, type=self.edit_ctx_menu.type)
        # 進行中のスロットリング・一括削除タスクをすべてキャンセルして完了を待機
        tasks_to_cancel: list[asyncio.Task[Any]] = []
        for task in list(self._pending_throttle_tasks.values()):
            if not task.done():
                task.cancel()
                tasks_to_cancel.append(task)
        self._pending_throttle_tasks.clear()
        self._has_pending_throttle_request.clear()
        for task in list(self._bulk_delete_tasks):
            if not task.done():
                task.cancel()
                tasks_to_cancel.append(task)
        self._bulk_delete_tasks.clear()
        if tasks_to_cancel:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_cancel, return_exceptions=True),
                    timeout=3.0,
                )
            except TimeoutError:
                logger.warning("ProxyCog のバックグラウンドタスク停止がタイムアウトしました。")

    async def _repost_launcher_now(
        self,
        channel: discord.abc.Messageable,
        clicked_launcher: discord.Message | None = None,
    ) -> None:
        """新パネル送信が成功してから旧待機ボタンを削除し最下部へ再送信する。"""
        async with self._get_lock(channel.id):
            queued_map = self._pending_clicked_launchers.pop(channel.id, None) or {}
            if clicked_launcher is not None:
                queued_map[clicked_launcher.id] = clicked_launcher
            previous_launcher_id = self._latest_launcher_ids.get(channel.id)
            if previous_launcher_id is None:
                return
            try:
                new_launcher = await self.post_launcher(channel)
            except (
                discord.Forbidden,
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ):
                # 権限喪失・スレッドアーカイブ等で失敗した場合は60秒間バックオフして連続403/404を防ぐ
                self._last_launcher_repost_time[channel.id] = time.monotonic() + max(
                    0.0, 60.0 - LAUNCHER_THROTTLE_SECONDS
                )
                raise
            new_id = getattr(new_launcher, "id", None)
            exclude_ids = {new_id} if isinstance(new_id, int) else None
            await self._delete_previous_launcher(
                channel,
                clicked_launcher,
                extra_launchers=list(queued_map.values()),
                previous_launcher_id=previous_launcher_id,
                exclude_ids=exclude_ids,
            )
            self._last_launcher_repost_time[channel.id] = time.monotonic()

    def schedule_launcher_repost(
        self,
        channel: discord.abc.Messageable,
        clicked_launcher: discord.Message | None = None,
    ) -> asyncio.Task[None]:
        """待機ボタンの再送信を5秒ごとにスロットリングしてスケジュールする。

        5秒以内に連続で呼び出された場合は、最新のメッセージが送信された後に
        最下部に必ず1度だけボタンが再送信されるようにタイマー制御（トレーリングスロットル）します。
        """
        channel_id = channel.id
        if clicked_launcher is not None:
            per_ch = self._pending_clicked_launchers.setdefault(channel_id, {})
            per_ch[clicked_launcher.id] = clicked_launcher

        if channel_id in self._pending_throttle_tasks and not self._pending_throttle_tasks[channel_id].done():
            self._has_pending_throttle_request[channel_id] = True
            return self._pending_throttle_tasks[channel_id]

        async def _worker() -> None:
            try:
                while True:
                    self._has_pending_throttle_request[channel_id] = False
                    now = time.monotonic()
                    last_time = self._last_launcher_repost_time.get(channel_id, 0.0)
                    elapsed = now - last_time
                    wait_sec = LAUNCHER_THROTTLE_SECONDS - elapsed
                    if wait_sec > 0:
                        await asyncio.sleep(wait_sec)

                    await self._repost_launcher_now(channel)

                    # スリープ中や再送信処理中にさらにリクエストが来ていた場合はもう一度最新位置へ更新
                    if not self._has_pending_throttle_request.get(channel_id, False):
                        break
            except asyncio.CancelledError:
                pass
            except (
                discord.Forbidden,
                discord.HTTPException,
                discord.RateLimited,
                aiohttp.ClientError,
                TimeoutError,
            ) as exc:
                logger.debug("待機ボタン再送信に失敗しました (channel=%s): %s", channel_id, exc)
            finally:
                if self._pending_throttle_tasks.get(channel_id) is asyncio.current_task():
                    self._pending_throttle_tasks.pop(channel_id, None)
                    self._has_pending_throttle_request.pop(channel_id, None)

        task = asyncio.create_task(_worker())
        self._pending_throttle_tasks[channel_id] = task
        return task

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """通常メッセージが送られた際にも待機ボタンを最新位置（最下部）へ再送信する（5秒スロットリング）。"""
        # Bot 自身の送信（Webhook含む）やギルド外メッセージは無視
        if message.guild is None or message.author.bot or message.webhook_id is not None:
            return

        channel = message.channel
        # 該当チャンネルに一度でも /proxy が設置されている場合のみ発動
        if channel.id not in self._latest_launcher_ids:
            return

        self.schedule_launcher_repost(channel)

    async def _handle_message_delete_event(
        self,
        channel_id: int,
        deleted_message_id: int,
        *,
        ignore_reply_msg_ids: set[int] | None = None,
    ) -> None:
        """メッセージ削除を検知し、削除ログ記録と該当返信概要の「削除されたメッセージ」更新を行う。"""
        if (
            getattr(self.bot.storage, "is_closed", False) is True
            or getattr(self.bot, "_closing", False) is True
            or getattr(self.bot, "_resetting_storage", False) is True
        ):
            return
        reset_epoch_before = getattr(self.bot, "_storage_reset_epoch", 0)
        # 1. 削除されたのがプロキシ送信メッセージ自身であれば削除済みフラグを立ててログチャンネルへ通知
        if self.bot.storage.mark_proxy_message_deleted(deleted_message_id):
            rec = self.bot.storage.get_proxy_message(deleted_message_id)
            if rec is not None:
                await send_audit_log(
                    self.bot,
                    rec.guild_id,
                    build_delete_audit_embed(rec),
                )

        # 2. 削除されたメッセージに返信していたプロキシメッセージを DB インデックスから O(1) 検索
        reply_targets = self.bot.storage.get_replies_to_target(deleted_message_id)
        if not reply_targets:
            return

        bot_user = self.bot.user
        if bot_user is None:
            return

        # チャンネルごとにまとめてピンポイントで更新（9000人規模でのAPI呼び出しを最小限に抑制）
        by_channel: dict[int, list[int]] = {}
        for ch_id, proxy_msg_id in reply_targets:
            if ignore_reply_msg_ids and proxy_msg_id in ignore_reply_msg_ids:
                continue
            by_channel.setdefault(ch_id, []).append(proxy_msg_id)

        for ch_id, msg_ids in by_channel.items():
            if (
                getattr(self.bot, "_closing", False) is True
                or getattr(self.bot, "_resetting_storage", False) is True
                or getattr(self.bot.storage, "is_closed", False) is True
                or getattr(self.bot, "_storage_reset_epoch", 0) != reset_epoch_before
            ):
                break
            channel = self.bot.get_channel(ch_id)
            if channel is None:
                try:
                    channel = await asyncio.wait_for(self.bot.fetch_channel(ch_id), timeout=15.0)
                except Exception:
                    continue

            if not hasattr(channel, "fetch_message"):
                continue

            try:
                target_channel, thread = await resolve_webhook_target(channel)
                webhook = await get_or_create_proxy_webhook(target_channel, bot_user.id)
            except Exception:
                continue

            for proxy_msg_id in msg_ids[:50]:
                if (
                    getattr(self.bot, "_closing", False) is True
                    or getattr(self.bot, "_resetting_storage", False) is True
                    or getattr(self.bot.storage, "is_closed", False) is True
                    or getattr(self.bot, "_storage_reset_epoch", 0) != reset_epoch_before
                ):
                    return
                try:
                    async with self._get_message_lock(proxy_msg_id):
                        msg = await safe_discord_call(
                            lambda mid=proxy_msg_id, ch=channel: ch.fetch_message(mid),
                            context="proxy.delete_sync.fetch_message",
                        )
                        if msg is None:
                            continue
                        if (
                            getattr(self.bot, "_closing", False) is True
                            or getattr(self.bot, "_resetting_storage", False) is True
                            or getattr(self.bot.storage, "is_closed", False) is True
                            or getattr(self.bot, "_storage_reset_epoch", 0) != reset_epoch_before
                        ):
                            return
                        raw_content = msg.content or ""
                        new_content, changed = mark_reply_header_as_deleted(
                            raw_content, deleted_message_id=deleted_message_id
                        )
                        if not (changed and new_content != raw_content):
                            continue
                        edit_kwargs: dict[str, Any] = {
                            "message_id": msg.id,
                            "content": new_content,
                            "allowed_mentions": discord.AllowedMentions.none(),
                        }
                        if thread is not None:
                            edit_kwargs["thread"] = thread
                        try:
                            await retry_on_ratelimit(
                                lambda kw=edit_kwargs, wh=webhook: wh.edit_message(**kw),
                                context="proxy.delete_sync.edit_message",
                            )
                        except discord.NotFound as exc:
                            if getattr(exc, "code", None) != 10015:
                                continue
                            _invalidate_proxy_webhook_cache(target_channel)
                            webhook = await get_or_create_proxy_webhook(target_channel, bot_user.id)
                            await safe_discord_call(
                                lambda kw=edit_kwargs, wh=webhook: wh.edit_message(**kw),
                                context="proxy.delete_sync.edit_message_retry",
                            )
                except Exception as exc:
                    logger.debug("削除連動の返信ヘッダー更新に失敗しました: %s", exc)

    def _is_delete_event_relevant(self, message_id: int) -> bool:
        """削除対象がプロキシ送信メッセージまたは返信先インデックスに存在するか高速確認する。"""
        rec = self.bot.storage.get_proxy_message(message_id)
        if rec is not None and not getattr(rec, "is_deleted", False):
            return True
        return bool(self.bot.storage.get_replies_to_target(message_id))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """メッセージ削除検知リスナー。"""
        if payload.guild_id is None:
            return
        if (
            getattr(self.bot, "_closing", False) is True
            or getattr(self.bot, "_resetting_storage", False) is True
            or getattr(self.bot.storage, "is_closed", False) is True
        ):
            return
        if not self._is_delete_event_relevant(payload.message_id):
            return
        if len(self._bulk_delete_tasks) >= 32:
            logger.debug("削除連動タスク滞留上限超過のため個別削除イベントをスキップします")
            return
        reset_epoch_before = getattr(self.bot, "_storage_reset_epoch", 0)

        async def _process_single() -> None:
            async with self._bulk_delete_semaphore:
                if (
                    getattr(self.bot, "_closing", False) is True
                    or getattr(self.bot, "_resetting_storage", False) is True
                    or getattr(self.bot.storage, "is_closed", False) is True
                    or getattr(self.bot, "_storage_reset_epoch", 0) != reset_epoch_before
                ):
                    return
                try:
                    async with asyncio.timeout(60.0):
                        await self._handle_message_delete_event(
                            payload.channel_id, payload.message_id
                        )
                except TimeoutError:
                    logger.debug("個別削除連動処理がタイムアウトしたため打ち切ります")
                except Exception as exc:
                    logger.debug("個別削除イベント処理中にエラー: %s", exc)

        task = asyncio.create_task(
            _process_single(),
            name=f"proxy-single-delete-{payload.channel_id}-{payload.message_id}",
        )
        self._bulk_delete_tasks.add(task)
        task.add_done_callback(self._bulk_delete_tasks.discard)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        """メッセージ一括削除検知リスナー。"""
        if payload.guild_id is None:
            return
        if (
            getattr(self.bot, "_closing", False) is True
            or getattr(self.bot, "_resetting_storage", False) is True
            or getattr(self.bot.storage, "is_closed", False) is True
        ):
            return
        deleted_set = set(payload.message_ids)
        message_ids = [mid for mid in payload.message_ids if self._is_delete_event_relevant(mid)]
        if not message_ids:
            return
        if len(self._bulk_delete_tasks) >= 32:
            logger.debug("削除連動タスク滞留上限超過のため一括削除イベントをスキップします")
            return
        reset_epoch_before = getattr(self.bot, "_storage_reset_epoch", 0)

        async def _process_bulk() -> None:
            async with self._bulk_delete_semaphore:
                try:
                    async with asyncio.timeout(120.0):
                        for idx, msg_id in enumerate(message_ids):
                            if (
                                getattr(self.bot, "_closing", False) is True
                                or getattr(self.bot, "_resetting_storage", False) is True
                                or getattr(self.bot.storage, "is_closed", False) is True
                                or getattr(self.bot, "_storage_reset_epoch", 0) != reset_epoch_before
                            ):
                                return
                            try:
                                await self._handle_message_delete_event(
                                    payload.channel_id,
                                    msg_id,
                                    ignore_reply_msg_ids=deleted_set,
                                )
                            except Exception as exc:
                                logger.debug("一括削除イベント処理中にエラー: %s", exc)
                            if idx + 1 < len(message_ids):
                                await asyncio.sleep(0)
                except TimeoutError:
                    logger.debug("一括削除連動処理が総時間上限を超過したため打ち切ります")

        task = asyncio.create_task(
            _process_bulk(),
            name=f"proxy-bulk-delete-{payload.channel_id}",
        )
        self._bulk_delete_tasks.add(task)
        task.add_done_callback(self._bulk_delete_tasks.discard)

    async def _context_menu_toggle_reply(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """メッセージ右クリックで返信先をセット/トグル解除する。"""
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでだけ利用できるからね。そして天は鳴き、大地は震えるだろうね", ephemeral=True
            )
            return

        if not can_use_proxy(interaction.user, self.bot.storage, interaction.guild.id):
            await interaction.response.send_message(
                "申し訳ないが権限がないのでNG",
                ephemeral=True,
            )
            return

        key = (interaction.user.id, interaction.channel.id)
        current_data = self._pending_replies.get(key)
        current_target_id = current_data[0] if current_data else None

        if current_target_id == message.id:
            # 同じメッセージに対して2回発火された場合はキャンセル
            del self._pending_replies[key]
            await interaction.response.send_message(
                "返信先の指定を解除したゾ。喜ぶん宿",
                ephemeral=True,
            )
        else:
            # 新規または別メッセージの場合は「直接返信する」「返信先に設定する」を選択させる
            raw_content = message.clean_content or message.content or ""
            # 返信付きメッセージの場合は1行目を除去して本文のみ記録
            content_preview = strip_reply_header(raw_content)

            display_author = message.author.display_name
            cached_wh = _PROXY_WEBHOOK_CACHE.get(
                getattr(interaction.channel, "parent_id", None) or interaction.channel.id
            )
            known_wh_ids = {cached_wh.id} if cached_wh is not None else set()
            proxy_author_id = extract_proxy_author_id(
                message, storage=self.bot.storage, allowed_webhook_ids=known_wh_ids
            )
            if proxy_author_id is not None and interaction.guild is not None:
                real_member = interaction.guild.get_member(proxy_author_id)
                if real_member:
                    display_author = real_member.display_name

            display_snippet = content_preview if content_preview else "(添付ファイルなど)"
            if len(display_snippet) > 30:
                display_snippet = display_snippet[:27] + "..."

            view = ReplyActionChoiceView(
                cog=self,
                target_message=message,
                content_preview=content_preview,
                display_author=display_author,
                prompt_interaction=interaction,
            )
            await interaction.response.send_message(
                f"返信のやり方を選んでくれよな～頼むよ～:\n"
                f"> **{display_author}**: {display_snippet}",
                view=view,
                ephemeral=True,
            )

    async def _context_menu_delete_proxy(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """メッセージ右クリック「メッセージを削除」から実行された場合の削除確認ハンドラ。"""
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できます。", ephemeral=True
            )
            return

        # プロキシメッセージ判定（DB 照合・不可視埋め込み ID・旧コンポーネント ID）
        cached_wh = _PROXY_WEBHOOK_CACHE.get(
            getattr(interaction.channel, "parent_id", None) or interaction.channel.id
        )
        known_wh_ids = {cached_wh.id} if cached_wh is not None else set()
        author_id = extract_proxy_author_id(
            message, storage=self.bot.storage, allowed_webhook_ids=known_wh_ids
        )

        if author_id is None:
            # 該当メッセージがボット自身の通常メッセージか確認（待機パネル等）
            ch_perms = (
                interaction.channel.permissions_for(interaction.user)
                if isinstance(interaction.user, discord.Member)
                and hasattr(interaction.channel, "permissions_for")
                else None
            )
            can_manage_msgs = (
                bool(ch_perms.manage_messages)
                if ch_perms is not None
                else False
            )
            if (
                interaction.client.user
                and message.author.id == interaction.client.user.id
                and can_manage_msgs
            ):
                author_id = interaction.user.id
            else:
                await interaction.response.send_message(
                    "これ代替送信メッセージじゃないやん！（削除でき）ないです",
                    ephemeral=True,
                )
                return

        if interaction.user.id != author_id:
            await interaction.response.send_message(
                "あっおい待てい（江戸っ子）、本人以外は削除できないゾ",
                ephemeral=True,
            )
            return

        view = ConfirmDeleteView(
            target_message=message,
            author_id=author_id,
            prompt_interaction=interaction,
        )
        await interaction.response.send_message(
            "メッセージ削除いいすかぁ？",
            view=view,
            ephemeral=True,
        )

    async def _context_menu_edit_proxy(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """メッセージ右クリック「メッセージを編集」から実行された場合の編集モーダル起動ハンドラ。"""
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message(
                "サーバー内のチャンネルでのみ利用できます。", ephemeral=True
            )
            return

        cached_wh = _PROXY_WEBHOOK_CACHE.get(
            getattr(interaction.channel, "parent_id", None) or interaction.channel.id
        )
        known_wh_ids = {cached_wh.id} if cached_wh is not None else set()
        author_id = extract_proxy_author_id(
            message, storage=self.bot.storage, allowed_webhook_ids=known_wh_ids
        )
        if author_id is None:
            await interaction.response.send_message(
                "これ代替送信メッセージじゃないやん！（編集でき）ないです",
                ephemeral=True,
            )
            return

        if interaction.user.id != author_id:
            await interaction.response.send_message(
                "あっおい待てい（江戸っ子）、本人以外は編集できないゾ",
                ephemeral=True,
            )
            return

        raw_content = getattr(message, "content", "") or ""
        initial_content = extract_editable_content(raw_content)

        modal = ProxyEditModal(
            cog=self,
            target_message=message,
            author_id=author_id,
            initial_content=initial_content,
        )
        await interaction.response.send_modal(modal)

    async def post_launcher(self, channel: discord.abc.Messageable) -> discord.Message:
        """指定チャンネルに送信開始ボタン付きメッセージを送信し、最新 ID を記録する。"""
        reset_epoch_before = getattr(self.bot, "_storage_reset_epoch", 0)
        launcher_view = ProxyLauncherView(self)
        message = await asyncio.wait_for(
            channel.send(
                embed=build_launcher_embed(),
                view=launcher_view,
            ),
            timeout=15.0,
        )
        # グローバル永続 View は cog_load で bot.add_view 済みのため、
        # メッセージ単位の ViewStore 登録を即座に解除してメモリリークを防ぐ
        launcher_view.stop()
        if (
            getattr(self.bot, "_storage_reset_epoch", 0) == reset_epoch_before
            and getattr(self.bot, "_resetting_storage", False) is not True
        ):
            self._latest_launcher_ids[channel.id] = message.id
            self._active_proxy_channels.add(channel.id)
            self.bot.storage.set_proxy_launcher(channel.id, message.id)
        return message

    async def _delete_previous_launcher(
        self,
        channel: discord.abc.Messageable,
        clicked_launcher: discord.Message | None,
        *,
        extra_launchers: list[discord.Message] | None = None,
        previous_launcher_id: int | None = None,
        exclude_ids: set[int] | None = None,
    ) -> None:
        latest_id = (
            previous_launcher_id
            if previous_launcher_id is not None
            else self._latest_launcher_ids.get(channel.id)
        )
        deleted_ids: set[int] = set(exclude_ids) if exclude_ids else set()
        if latest_id is not None and latest_id not in deleted_ids:
            deleted_ids.add(latest_id)
            try:
                partial = channel.get_partial_message(latest_id)
                await asyncio.wait_for(partial.delete(), timeout=15.0)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass

        candidates: list[discord.Message] = []
        if clicked_launcher is not None:
            candidates.append(clicked_launcher)
        if extra_launchers:
            candidates.extend(extra_launchers)

        for msg in candidates:
            if msg.id in deleted_ids:
                continue
            deleted_ids.add(msg.id)
            try:
                await asyncio.wait_for(msg.delete(), timeout=15.0)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass

    async def resolve_reply_target(
        self,
        *,
        channel: discord.abc.Messageable,
        user_id: int,
        user: discord.abc.User | None = None,
        reply_to: str | None = None,
        direct_reply_target: tuple[int, str] | None = None,
        expected_pending_target: tuple[int, str] | None = None,
    ) -> tuple[discord.Message | None, str | None, tuple[int, int] | None, tuple[int, str] | None]:
        """返信先メッセージとキャッシュ情報を解決する。

        明示的に指定された返信先やセット済み返信先が取得できない場合は、
        黙って通常送信せず ProxyError を送出する。
        """
        reply_message: discord.Message | None = None
        reply_content_override: str | None = None
        pending_key: tuple[int, int] | None = (user_id, channel.id)
        pending_data: tuple[int, str] | None = None
        target_msg_id: int | None = None
        from_pending = False

        if reply_to:
            is_guild_channel = isinstance(
                channel, (discord.abc.GuildChannel, discord.Thread)
            ) or isinstance(getattr(channel, "guild", None), discord.Guild)
            member = _resolve_channel_member(channel, user) if user is not None else None
            if is_guild_channel:
                if member is None or not hasattr(channel, "permissions_for"):
                    raise ProxyError(
                        "このチャンネルのメッセージ履歴権限を確認できなかったため、返信先を指定できないゾ。"
                    )
                perms = channel.permissions_for(member)
                if not isinstance(perms, discord.Permissions):
                    raise ProxyError(
                        "このチャンネルのメッセージ履歴権限を確認できなかったため、返信先を指定できないゾ。"
                    )
                if not perms.view_channel or not perms.read_message_history:
                    raise ProxyError(
                        "このチャンネルのメッセージ履歴を閲覧する権限がないため、返信先を指定できないゾ。"
                    )
            elif member is not None and hasattr(channel, "permissions_for"):
                perms = channel.permissions_for(member)
                if not getattr(perms, "read_message_history", False):
                    raise ProxyError(
                        "このチャンネルのメッセージ履歴を閲覧する権限がないため、返信先を指定できないゾ。"
                    )
            try:
                target_msg_id = int(reply_to.strip())
            except ValueError as exc:
                raise ProxyError(
                    "返信先のメッセージIDが不正だゾ。候補から選ぶか正しいメッセージIDを指定してくれよな～"
                ) from exc
        elif direct_reply_target is not None:
            target_msg_id, reply_content_override = direct_reply_target
        else:
            if expected_pending_target is not None:
                current_pending = self._pending_replies.get(pending_key)
                if current_pending != expected_pending_target:
                    raise ProxyError(
                        "入力中に返信先が変更または解除されたゾ。もう一度やり直してくれよな～"
                    )
            pending_data = self._pending_replies.pop(pending_key, None)
            if pending_data is not None:
                target_msg_id, reply_content_override = pending_data
                from_pending = True

        if target_msg_id is not None:
            if not hasattr(channel, "fetch_message"):
                if from_pending and pending_data is not None:
                    self.set_pending_reply(pending_key, pending_data)
                raise ProxyError("このチャンネルでは返信先メッセージを取得できないゾ。")
            try:
                reply_message = await channel.fetch_message(target_msg_id)
            except discord.NotFound as exc:
                msg = (
                    "返信先のメッセージが見つからないゾ（削除されたみたいだゾ）。返信先の指定を解除したゾ。"
                    if from_pending
                    else "返信先のメッセージが見つからないゾ（削除されたみたいだゾ）。"
                )
                raise ProxyError(msg, restore_pending=not from_pending) from exc
            except discord.Forbidden as exc:
                if from_pending and pending_data is not None:
                    self.set_pending_reply(pending_key, pending_data)
                raise ProxyError(
                    "返信先のメッセージを読み取る権限がないゾ。"
                ) from exc
            except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError) as exc:
                if from_pending and pending_data is not None:
                    self.set_pending_reply(pending_key, pending_data)
                raise ProxyError(
                    "返信先メッセージの取得に失敗したゾ。ちょっと待ってからやり直してくれよな～"
                ) from exc

        return reply_message, reply_content_override, pending_key, pending_data

    async def build_proxy_message_content(
        self,
        *,
        guild: discord.Guild | None,
        content: str,
        reply_message: discord.Message | None = None,
        reply_content_override: str | None = None,
    ) -> tuple[str, str]:
        """絵文字展開・返信ヘッダー付与・文字数検証を行い、(送信本文, DB記録用本文) を返す。"""
        sanitized_content = strip_invisible_meta(content)
        emoji_map = await self.get_available_emojis(guild)
        processed_content = expand_custom_emojis(sanitized_content, emoji_map)

        final_content = processed_content
        if reply_message is None:
            first_line, sep, rest = final_content.partition("\n")
            if is_reply_header_line(first_line):
                final_content = f"\u200b{first_line}{sep}{rest}"
                processed_content = final_content
        else:
            reply_header = format_reply_header(
                reply_message,
                cached_content=reply_content_override,
                storage=self.bot.storage,
            )
            final_content = f"{reply_header}\n{processed_content}"

        if len(final_content) > DISCORD_MESSAGE_MAX_LENGTH:
            raise ProxyError(
                f"文字数制限（{DISCORD_MESSAGE_MAX_LENGTH}文字）を超えているゾ（現在 {len(final_content)} 文字）。"
                "もう少し短くしてくれよな～頼むよ～"
            )

        return final_content, processed_content

    def _try_reserve_user_cooldown(self, user_id: int) -> tuple[float | None, float]:
        """ユーザー単位の 2 秒クールダウンを検査し、通過したら (旧時刻, 予約時刻) を返す。"""
        now = time.monotonic()
        prev_sent = self._user_cooldowns.get(user_id)
        if prev_sent is not None:
            elapsed = now - prev_sent
            if elapsed < PROXY_USER_COOLDOWN_SECONDS:
                remaining = PROXY_USER_COOLDOWN_SECONDS - elapsed
                raise ProxyError(
                    f"連打しすぎだゾ！あと {remaining:.1f} 秒待ってから送り直してくれよな～頼むよ～"
                )
        self._user_cooldowns.pop(user_id, None)
        self._user_cooldowns[user_id] = now
        self._trim_dict(self._user_cooldowns, MAX_CACHE_ENTRIES)
        return prev_sent, now

    def _restore_user_cooldown(
        self, user_id: int, reservation: tuple[float | None, float] | None
    ) -> None:
        """自分が予約した時刻が別リクエストに上書きされていない場合のみクールダウンを復元する。"""
        if reservation is None:
            return
        prev_sent, reserved_at = reservation
        if self._user_cooldowns.get(user_id) != reserved_at:
            return
        if prev_sent is None:
            self._user_cooldowns.pop(user_id, None)
        else:
            self._user_cooldowns[user_id] = prev_sent

    async def send_proxy_message(
        self,
        interaction: discord.Interaction,
        content: str,
        clicked_launcher: discord.Message | None,
        *,
        repost_launcher: bool = True,
        reply_message: discord.Message | None = None,
        reply_content_override: str | None = None,
        mention_author: bool = True,
        file: discord.File | None = None,
        files: list[discord.File] | None = None,
        cooldown_reserved: bool = False,
    ) -> None:
        """Webhook で代替メッセージを送信し、必要に応じて待機ボタンを再送信する。"""
        channel = interaction.channel
        if channel is None or interaction.guild is None:
            raise ProxyError("この機能はサーバー内のチャンネルでだけ利用できるからね。そして天は鳴き、大地は震えるだろうね")

        if getattr(self.bot, "_resetting_storage", False) is True:
            raise ProxyError("現在データリセット処理中だゾ。少し待ってからもう一度実行してくれよな～")

        if self.bot.user is None:
            raise ProxyError("Bot の初期化ができてないゾ。ちょっと歯ぁ当たんよ～")

        if not can_use_proxy(interaction.user, self.bot.storage, interaction.guild.id):
            raise ProxyError(
                "この機能を使う権限がないゾ。この機能はロール制限がかかっているゾ。"
            )

        ensure_channel_send_permission(channel, interaction.user)
        suppress_embeds = _should_suppress_embeds(channel, interaction.user)

        prev_cooldown: tuple[float | None, float] | None = None
        if not cooldown_reserved:
            prev_cooldown = self._try_reserve_user_cooldown(interaction.user.id)

        bot_user_id = self.bot.user.id
        try:
            raw_name = (interaction.user.display_name or "User").replace("```", "'''")
            for forbidden_word in ("discord", "clyde", "everyone", "here"):
                raw_name = re.sub(
                    forbidden_word,
                    lambda m: m.group(0)[0] + "\u200b" + m.group(0)[1:],
                    raw_name,
                    flags=re.IGNORECASE,
                )
            username = (raw_name.strip()[:80].strip() or "User")
            if len(username) < 2:
                username = f"{username}\u200b"
            avatar_url = interaction.user.display_avatar.url

            final_content, processed_content = await self.build_proxy_message_content(
                guild=interaction.guild,
                content=content,
                reply_message=reply_message,
                reply_content_override=reply_content_override,
            )

            target_channel, thread = await resolve_webhook_target(channel)
            webhook = await get_or_create_proxy_webhook(target_channel, bot_user_id)

            # メンション入切: 返信時のみ返信先ユーザー1名だけを許可し、本文中の任意ユーザーメンション爆撃を防止
            if mention_author and reply_message is not None:
                reply_proxy_author_id = extract_proxy_author_id(
                    reply_message,
                    storage=self.bot.storage,
                    allowed_webhook_ids={webhook.id},
                )
                mention_target: discord.abc.Snowflake = (
                    discord.Object(id=reply_proxy_author_id)
                    if reply_proxy_author_id is not None
                    else reply_message.author
                )
                allowed_mentions = discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    users=[mention_target],
                )
            else:
                allowed_mentions = discord.AllowedMentions.none()

            attach_files: list[discord.File] = []
            if files:
                attach_files.extend(files)
            if file is not None:
                attach_files.append(file)

            send_kwargs: dict[str, Any] = {
                "content": final_content,
                "username": username,
                "avatar_url": avatar_url,
                "allowed_mentions": allowed_mentions,
                "wait": True,
            }
            if thread is not None:
                send_kwargs["thread"] = thread
            if len(attach_files) == 1:
                send_kwargs["file"] = attach_files[0]
            elif len(attach_files) > 1:
                send_kwargs["files"] = attach_files
            if suppress_embeds:
                send_kwargs["suppress_embeds"] = True

            async def _send_via_webhook(wh: discord.Webhook) -> discord.WebhookMessage:
                for f in attach_files:
                    f.reset()
                return await wh.send(**send_kwargs)

            reset_epoch_before = getattr(self.bot, "_storage_reset_epoch", 0)
            try:
                sent_msg = await retry_on_ratelimit(
                    lambda: _send_via_webhook(webhook),
                    context="proxy.webhook_send",
                    retry_network_errors=False,
                )
            except discord.NotFound as exc:
                if getattr(exc, "code", None) != 10015:
                    raise
                _invalidate_proxy_webhook_cache(target_channel)
                webhook = await get_or_create_proxy_webhook(target_channel, bot_user_id)
                sent_msg = await retry_on_ratelimit(
                    lambda: _send_via_webhook(webhook),
                    context="proxy.webhook_send_retry",
                    retry_network_errors=False,
                )

            self._user_cooldowns[interaction.user.id] = time.monotonic()
            self._trim_dict(self._user_cooldowns, MAX_CACHE_ENTRIES)

            # 暗号化ログ・返信ツリー逆引き用に DB へ記録
            recorded_content = processed_content
            if not recorded_content and attach_files:
                file_names = ", ".join(f.filename for f in attach_files)
                recorded_content = f"[添付ファイル: {file_names}]"
            sent_msg_id = getattr(sent_msg, "id", None)
            if (
                isinstance(sent_msg_id, int)
                and getattr(self.bot, "_storage_reset_epoch", 0) == reset_epoch_before
                and getattr(self.bot, "_resetting_storage", False) is not True
            ):
                self.bot.storage.record_proxy_message(
                    proxy_msg_id=sent_msg_id,
                    guild_id=interaction.guild.id,
                    channel_id=channel.id,
                    author_id=interaction.user.id,
                    content=recorded_content,
                    reply_target_id=reply_message.id if reply_message is not None else None,
                )
        except Exception:
            if not cooldown_reserved:
                self._restore_user_cooldown(interaction.user.id, prev_cooldown)
            raise

        if repost_launcher:
            self.schedule_launcher_repost(channel, clicked_launcher)

    @app_commands.command(
        name="proxy",
        description="メッセージ代替送信パネルを設置・削除するゾ",
    )
    @app_commands.guild_only()
    async def setup_proxy(self, interaction: discord.Interaction) -> None:
        channel = interaction.channel
        guild = interaction.guild
        if channel is None or guild is None:
            await interaction.response.send_message(
                "チャンネル情報を取得できなかったゾ。お兄さん許して～", ephemeral=True
            )
            return

        if not can_manage_bot(interaction.user, self.bot.storage, guild.id):
            await interaction.response.send_message(
                "パネルの設置は管理者または許可された管理ロールのみ実行できるゾ。",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            async with self._get_lock(channel.id):
                if channel.id in self._latest_launcher_ids:
                    await self._delete_previous_launcher(channel, None)
                    self._latest_launcher_ids.pop(channel.id, None)
                    self._active_proxy_channels.discard(channel.id)
                    self._last_launcher_repost_time.pop(channel.id, None)
                    self._has_pending_throttle_request.pop(channel.id, None)
                    self._pending_clicked_launchers.pop(channel.id, None)
                    self.bot.storage.set_proxy_launcher(channel.id, None)
                    pending_task = self._pending_throttle_tasks.get(channel.id)
                    if pending_task is not None and not pending_task.done():
                        pending_task.cancel()
                    result_message = "プロキシパネルを削除したゾ。"
                else:
                    await self.post_launcher(channel)
                    result_message = "工事完了です..."
        except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
            await interaction.followup.send(
                "プロキシパネルの設置または削除に失敗したゾ。（権限不足の可能性）濃いすか？",
                ephemeral=True,
            )
            return

        await interaction.followup.send(result_message, ephemeral=True)

    @app_commands.command(
        name="say",
        description="メッセージをボットが代わりに送信するゾ。（メッセージが）いっぱいいっぱい裕次郎",
    )
    @app_commands.describe(
        message="送信するメッセージ内容",
        reply_to="返信先メッセージ（候補から選択、またはメッセージID）",
        mention="返信時に相手へ通知するか（デフォルト: ON）",
    )
    @app_commands.guild_only()
    async def say_proxy(
        self,
        interaction: discord.Interaction,
        message: app_commands.Range[str, 1, 2000],
        reply_to: str | None = None,
        mention: bool = True,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        channel = interaction.channel
        guild = interaction.guild
        if channel is None or guild is None:
            await interaction.followup.send(
                "サーバー内のチャンネルでだけ利用できるからね。そして天は鳴き、大地は震えるだろうね", ephemeral=True
            )
            return

        if not can_use_proxy(interaction.user, self.bot.storage, guild.id):
            await interaction.followup.send(
                "この機能を使う権限がないゾ。この機能はロール制限がかかっているゾ。",
                ephemeral=True,
            )
            return

        try:
            ensure_channel_send_permission(channel, interaction.user)
        except ProxyError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        if not strip_invisible_meta(message).strip():
            await interaction.followup.send(
                "送信するメッセージが空だゾ。何か入力してくれよな～頼むよ～",
                ephemeral=True,
            )
            return

        pending_key: tuple[int, int] | None = None
        pending_data: tuple[int, str] | None = None

        try:
            (
                reply_message,
                reply_content_override,
                pending_key,
                pending_data,
            ) = await self.resolve_reply_target(
                channel=channel,
                user_id=interaction.user.id,
                user=interaction.user,
                reply_to=reply_to,
            )

            # チャンネルに待機パネルが設置されている場合は、/say 実行後も最下部へ再送信する
            should_repost = channel.id in self._latest_launcher_ids
            await self.send_proxy_message(
                interaction=interaction,
                content=message,
                clicked_launcher=None,
                repost_launcher=should_repost,
                reply_message=reply_message,
                reply_content_override=reply_content_override,
                mention_author=mention,
            )
        except ProxyError as exc:
            if (
                exc.restore_pending
                and pending_key
                and pending_data is not None
                and pending_key not in self._pending_replies
            ):
                self.set_pending_reply(pending_key, pending_data)
            await interaction.followup.send(str(exc), ephemeral=True)
        except Exception as exc:
            if is_ratelimited_error(exc):
                if pending_key and pending_data is not None and pending_key not in self._pending_replies:
                    self.set_pending_reply(pending_key, pending_data)
                await interaction.followup.send(format_ratelimit_message(exc), ephemeral=True)
            elif isinstance(exc, (discord.HTTPException, aiohttp.ClientError, TimeoutError)):
                logger.warning("直接代替送信に失敗しました: %s", exc)
                if pending_key and pending_data is not None and pending_key not in self._pending_replies:
                    self.set_pending_reply(pending_key, pending_data)
                await interaction.followup.send(
                    "送信ダメみたいですね（失敗）ちょっと待ってから送りなおしてくれよな～頼むよ～",
                    ephemeral=True,
                )
            else:
                if pending_key and pending_data is not None and pending_key not in self._pending_replies:
                    self.set_pending_reply(pending_key, pending_data)
                raise exc
        else:
            try:
                await interaction.delete_original_response()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                pass

    @app_commands.command(
        name="media",
        description="画像・動画・音声・テキストをボットが代わりに送信するゾ（最大4枚・各10MB）。",
    )
    @app_commands.describe(
        file="送信するファイル 1枚目（画像・動画・音声・テキスト / 各最大10MB）",
        file2="送信するファイル 2枚目（省略可）",
        file3="送信するファイル 3枚目（省略可）",
        file4="送信するファイル 4枚目（省略可）",
        message="ファイルと一緒に送信するテキスト（省略可）",
        spoiler="添付ファイルにスポイラーを付けるか（デフォルト: OFF）",
        reply_to="返信先メッセージ（候補から選択、またはメッセージID）",
        mention="返信時に相手へ通知するか（デフォルト: ON）",
    )
    @app_commands.guild_only()
    async def media_proxy(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        file2: discord.Attachment | None = None,
        file3: discord.Attachment | None = None,
        file4: discord.Attachment | None = None,
        message: app_commands.Range[str, 1, 2000] | None = None,
        spoiler: bool = False,
        reply_to: str | None = None,
        mention: bool = True,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        channel = interaction.channel
        guild = interaction.guild
        if channel is None or guild is None:
            await interaction.followup.send(
                "サーバー内のチャンネルでだけ利用できるからね。そして天は鳴き、大地は震えるだろうね",
                ephemeral=True,
            )
            return

        if not can_use_proxy(interaction.user, self.bot.storage, guild.id):
            await interaction.followup.send(
                "この機能を使う権限がないゾ。この機能はロール制限がかかっているゾ。",
                ephemeral=True,
            )
            return

        try:
            ensure_channel_send_permission(channel, interaction.user)
        except ProxyError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        attachments: list[discord.Attachment] = [
            att for att in (file, file2, file3, file4) if att is not None
        ]
        for att in attachments:
            filename_lower = att.filename.lower()
            if filename_lower.endswith(BLOCKED_MEDIA_EXTENSIONS):
                await interaction.followup.send(
                    "圧縮ファイルや実行可能ファイル、危険・不明な形式のファイルは受け付けないゾ。",
                    ephemeral=True,
                )
                return

            raw_content_type = (att.content_type or "").split(";", 1)[0].strip().lower()
            is_blocked_mime = raw_content_type in BLOCKED_MEDIA_CONTENT_TYPES
            has_ext = "." in filename_lower.rsplit("/", 1)[-1]
            ext_allowed = filename_lower.endswith(ALLOWED_MEDIA_EXTENSIONS)
            is_allowed_mime = (
                not is_blocked_mime
                and (
                    raw_content_type.startswith(ALLOWED_MEDIA_CONTENT_PREFIXES)
                    or raw_content_type in ALLOWED_TEXT_CONTENT_TYPES
                )
                and (ext_allowed or not has_ext)
            )
            is_allowed_ext = (
                not raw_content_type or raw_content_type == "application/octet-stream"
            ) and ext_allowed

            if not (is_allowed_mime or is_allowed_ext):
                await interaction.followup.send(
                    "画像・動画・音声・テキスト以外のファイル形式は受け付けないゾ。",
                    ephemeral=True,
                )
                return

            if att.size > MAX_MEDIA_SIZE_BYTES:
                await interaction.followup.send(
                    "ファイルサイズが大きすぎるゾ（1ファイル最大 10MB までだゾ）。",
                    ephemeral=True,
                )
                return

        total_estimated_size = sum(att.size for att in attachments)

        # 10MB ダウンロード前に返信先解決と文字数上限チェックを完了させる
        reply_message: discord.Message | None = None
        reply_content_override: str | None = None
        pending_key: tuple[int, int] | None = None
        pending_data: tuple[int, str] | None = None
        try:
            (
                reply_message,
                reply_content_override,
                pending_key,
                pending_data,
            ) = await self.resolve_reply_target(
                channel=channel,
                user_id=interaction.user.id,
                user=interaction.user,
                reply_to=reply_to,
            )
            await self.build_proxy_message_content(
                guild=guild,
                content=message or "",
                reply_message=reply_message,
                reply_content_override=reply_content_override,
            )
        except ProxyError as exc:
            if (
                exc.restore_pending
                and pending_key
                and pending_data is not None
                and pending_key not in self._pending_replies
            ):
                self.set_pending_reply(pending_key, pending_data)
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        try:
            prev_cooldown = self._try_reserve_user_cooldown(interaction.user.id)
        except ProxyError as exc:
            if (
                exc.restore_pending
                and pending_key
                and pending_data is not None
                and pending_key not in self._pending_replies
            ):
                self.set_pending_reply(pending_key, pending_data)
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        # ダウンロードとWebhookアップロードで往復約2倍の通信量を消費する（事前予約で競合防止）
        reset_epoch_before = getattr(self.bot, "_storage_reset_epoch", 0)
        reserve_date = datetime.now(JST).strftime("%Y-%m-%d")
        estimated_traffic = total_estimated_size * 2
        reserved, _ = self.bot.storage.try_reserve_daily_media_traffic(
            estimated_traffic,
            DAILY_MEDIA_QUOTA_BYTES,
            date_jst=reserve_date,
        )
        if not reserved:
            self._restore_user_cooldown(interaction.user.id, prev_cooldown)
            if pending_key and pending_data is not None and pending_key not in self._pending_replies:
                self.set_pending_reply(pending_key, pending_data)
            await interaction.followup.send(
                "本日のメディア送信通信量クォーター上限に達したため、今日はもう添付できないゾ。",
                ephemeral=True,
            )
            return

        reserved_traffic = estimated_traffic
        downloaded_bytes = 0
        sent_ok = False
        try:
            error_followup_msg: str | None = None
            sem_acquired = False
            try:
                async with asyncio.timeout(30.0):
                    await self._media_semaphore.acquire()
                sem_acquired = True
            except TimeoutError:
                error_followup_msg = "現在メディア送信が混み合っているゾ。少し待ってからもう一度試してくれよな～"

            if sem_acquired:
                discord_files: list[discord.File] = []
                try:
                    for att in attachments:
                        try:
                            data = await asyncio.wait_for(att.read(), timeout=30.0)
                        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError) as exc:
                            logger.warning("添付ファイルのダウンロードに失敗しました: %s", exc)
                            error_followup_msg = "ファイルの読み込みに失敗したゾ。もう一度試してくれよな～"
                            break

                        downloaded_bytes += len(data)
                        if len(data) > MAX_MEDIA_SIZE_BYTES:
                            del data
                            error_followup_msg = "ファイルサイズが大きすぎるゾ（1ファイル最大 10MB までだゾ）。"
                            break

                        buf = io.BytesIO(data)
                        del data
                        discord_files.append(
                            discord.File(
                                buf,
                                filename=att.filename,
                                spoiler=(spoiler or att.is_spoiler()),
                            )
                        )

                    if error_followup_msg is None and discord_files:
                        actual_traffic = downloaded_bytes * 2
                        if (
                            getattr(self.bot, "_storage_reset_epoch", 0) == reset_epoch_before
                            and getattr(self.bot, "_resetting_storage", False) is not True
                        ):
                            if actual_traffic > reserved_traffic:
                                extra_ok, _ = self.bot.storage.try_reserve_daily_media_traffic(
                                    actual_traffic - reserved_traffic,
                                    DAILY_MEDIA_QUOTA_BYTES,
                                    date_jst=reserve_date,
                                )
                                if not extra_ok:
                                    error_followup_msg = "本日のメディア送信通信量クォーター上限に達したため、今日はもう添付できないゾ。"
                                else:
                                    reserved_traffic = actual_traffic
                            elif actual_traffic < reserved_traffic:
                                self.bot.storage.adjust_daily_media_traffic(
                                    actual_traffic - reserved_traffic,
                                    date_jst=reserve_date,
                                )
                                reserved_traffic = actual_traffic

                    if error_followup_msg is None and discord_files:
                        try:
                            should_repost = channel.id in self._latest_launcher_ids
                            await asyncio.wait_for(
                                self.send_proxy_message(
                                    interaction=interaction,
                                    content=message or "",
                                    clicked_launcher=None,
                                    repost_launcher=should_repost,
                                    reply_message=reply_message,
                                    reply_content_override=reply_content_override,
                                    mention_author=mention,
                                    files=discord_files,
                                    cooldown_reserved=True,
                                ),
                                timeout=60.0,
                            )
                            sent_ok = True
                        except ProxyError as exc:
                            error_followup_msg = str(exc)
                        except Exception as exc:
                            if is_ratelimited_error(exc):
                                error_followup_msg = format_ratelimit_message(exc)
                            elif isinstance(exc, (discord.HTTPException, aiohttp.ClientError, TimeoutError)):
                                logger.warning("メディア代替送信に失敗しました: %s", exc)
                                error_followup_msg = "送信ダメみたいですね（失敗）ちょっと待ってから送りなおしてくれよな～頼むよ～"
                            else:
                                if pending_key and pending_data is not None and pending_key not in self._pending_replies:
                                    self.set_pending_reply(pending_key, pending_data)
                                raise exc
                finally:
                    for df in discord_files:
                        try:
                            df.close()
                        except Exception:
                            pass
                    self._media_semaphore.release()

            if sent_ok:
                try:
                    await interaction.delete_original_response()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                    pass
            elif error_followup_msg is not None:
                if (
                    pending_key
                    and pending_data is not None
                    and pending_key not in self._pending_replies
                    and getattr(self.bot, "_storage_reset_epoch", 0) == reset_epoch_before
                    and getattr(self.bot, "_resetting_storage", False) is not True
                ):
                    self.set_pending_reply(pending_key, pending_data)
                await interaction.followup.send(error_followup_msg, ephemeral=True)
        finally:
            if not sent_ok:
                if (
                    getattr(self.bot, "_storage_reset_epoch", 0) == reset_epoch_before
                    and getattr(self.bot, "_resetting_storage", False) is not True
                ):
                    self._restore_user_cooldown(interaction.user.id, prev_cooldown)
                    refund_traffic = max(0, reserved_traffic - downloaded_bytes)
                    if refund_traffic > 0:
                        self.bot.storage.adjust_daily_media_traffic(
                            -refund_traffic,
                            date_jst=reserve_date,
                        )

    @say_proxy.autocomplete("reply_to")
    @media_proxy.autocomplete("reply_to")
    async def say_reply_to_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """直近のチャンネル内メッセージをサジェストする。"""
        channel = interaction.channel
        if channel is None or not hasattr(channel, "history"):
            return []
        guild_id = interaction.guild.id if interaction.guild else None
        if not can_use_proxy(interaction.user, self.bot.storage, guild_id):
            return []
        is_guild_channel = (
            isinstance(channel, (discord.abc.GuildChannel, discord.Thread))
            or isinstance(getattr(channel, "guild", None), discord.Guild)
            or isinstance(interaction.guild, discord.Guild)
        )
        member = _resolve_channel_member(channel, interaction.user)
        if member is None and isinstance(interaction.guild, discord.Guild):
            uid = getattr(interaction.user, "id", None)
            if isinstance(uid, int):
                resolved = interaction.guild.get_member(uid)
                if isinstance(resolved, discord.Member):
                    member = resolved
        if is_guild_channel:
            if member is None or not hasattr(channel, "permissions_for"):
                return []
            perms = channel.permissions_for(member)
            if not isinstance(perms, discord.Permissions):
                return []
            if not perms.view_channel or not perms.read_message_history:
                return []
        elif member is not None and hasattr(channel, "permissions_for"):
            perms = channel.permissions_for(member)
            if not getattr(perms, "view_channel", False) or not getattr(
                perms, "read_message_history", False
            ):
                return []

        now = time.monotonic()
        cached_entry = self._autocomplete_cache.get(channel.id)
        if cached_entry is not None and (now - cached_entry[0]) < AUTOCOMPLETE_CACHE_TTL_SECONDS:
            items = cached_entry[1]
        else:
            cached_wh = _PROXY_WEBHOOK_CACHE.get(
                getattr(channel, "parent_id", None) or channel.id
            )
            known_wh_ids = {cached_wh.id} if cached_wh is not None else set()

            items = []
            try:
                async for msg in channel.history(limit=15):
                    # 待機パネルメッセージ自身などは除外
                    if (
                        interaction.client.user is not None
                        and msg.author.id == interaction.client.user.id
                        and msg.embeds
                        and msg.embeds[0].title == "メッセージ送信したりしなかったりしろ"
                    ):
                        continue

                    author_name = msg.author.display_name
                    proxy_author_id = extract_proxy_author_id(
                        msg,
                        storage=self.bot.storage,
                        allowed_webhook_ids=known_wh_ids,
                    )
                    if proxy_author_id is not None and interaction.guild is not None:
                        real_member = interaction.guild.get_member(proxy_author_id)
                        if real_member:
                            author_name = real_member.display_name

                    raw_content = msg.clean_content or msg.content or ""
                    # 返信メッセージの場合は1行目（ヘッダー）を除外して2行目から表示
                    content = strip_reply_header(raw_content)

                    if content:
                        content_snippet = " ".join(content.split())
                        if len(content_snippet) > 40:
                            content_snippet = content_snippet[:37] + "..."
                    else:
                        if msg.attachments:
                            content_snippet = "(添付ファイル)"
                        elif msg.embeds:
                            content_snippet = "(埋め込み)"
                        else:
                            # Message Content Intent が無効な場合は投稿日時を表示
                            created_jst = msg.created_at.astimezone(JST).strftime("%m/%d %H:%M")
                            content_snippet = f"({created_jst}のメッセージ)"

                    label = f"{author_name}: {content_snippet}"[:100]
                    value = str(msg.id)
                    items.append((label, value))
            except (discord.Forbidden, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError):
                return []

            self._autocomplete_cache.pop(channel.id, None)
            self._autocomplete_cache[channel.id] = (now, items)
            self._trim_dict(self._autocomplete_cache, 500)

        choices: list[app_commands.Choice[str]] = []
        current_lower = current.lower() if current else ""
        for label, value in items:
            if current_lower:
                if current_lower in label.lower() or current in value:
                    choices.append(app_commands.Choice(name=label, value=value))
            else:
                choices.append(app_commands.Choice(name=label, value=value))
            if len(choices) >= 10:
                break

        return choices


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(ProxyCog(bot))
