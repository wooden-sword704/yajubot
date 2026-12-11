"""暗号化ログ・プロキシ履歴・サーバーロール設定を永続化する SQLite ストレージ。"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import uuid
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

# サーバーロール設定に関わらず常に管理操作を許可する例外ユーザー ID (wooden_sword.704)
# 環境変数 BOT_OWNER_USER_ID が正の整数で指定されていればそちらを優先する
DEFAULT_OWNER_USER_ID: int = 1108317459125121096


def _resolve_owner_user_id() -> int:
    raw = os.environ.get("BOT_OWNER_USER_ID", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_OWNER_USER_ID


OWNER_USER_ID: int = _resolve_owner_user_id()
_CONFIGURED_OWNER_USER_ID: int | None = None


def set_configured_owner_user_id(owner_user_id: int | None) -> None:
    """BotConfig 等から明示指定されたオーナーユーザー ID を登録する。"""
    global _CONFIGURED_OWNER_USER_ID
    _CONFIGURED_OWNER_USER_ID = (
        int(owner_user_id) if owner_user_id is not None and int(owner_user_id) > 0 else None
    )


def get_owner_user_id() -> int:
    """現在の BOT_OWNER_USER_ID 環境変数（未設定時は BotConfig 指定値 → OWNER_USER_ID）を返す。"""
    raw = os.environ.get("BOT_OWNER_USER_ID", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    if _CONFIGURED_OWNER_USER_ID is not None:
        return _CONFIGURED_OWNER_USER_ID
    return OWNER_USER_ID

DEFAULT_DB_PATH = Path("data/yajubot.db")
DEFAULT_KEY_PATH = Path("data/.log_key")
DEFAULT_MAX_RECORDS = 1_000_000
_ZLIB_MAGIC_HEADER = b"\x00ZLIB\x00"
_MAX_DECOMPRESSED_BYTES = 1024 * 1024  # 1 MiB 上限
_SQLITE_INT64_MAX = (1 << 63) - 1

DEFAULT_DISBOARD_BOT_ID: int = 302050872383242240
DEFAULT_DISSOKU_BOT_ID: int = 761562078095867916
DEFAULT_DICOALL_BOT_ID: int = 903541413298450462
DEFAULT_DCAFE_BOT_ID: int = 850493201064132659
DEFAULT_BUMP_DELAY_MINUTES: int = 120
DEFAULT_UP_DELAY_MINUTES: int = 120
DEFAULT_DICOALL_DELAY_MINUTES: int = 60
DEFAULT_DCAFE_DELAY_MINUTES: int = 120
_UNSET: object = object()


JST = timezone(timedelta(hours=9))


def _now_jst_str() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _parse_jst_str_to_ts(raw: str) -> float | None:
    s = raw.strip()
    if s.endswith(" JST"):
        s = s[:-4].strip()
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST).timestamp()
    except ValueError:
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=JST)
            return dt.timestamp()
        except ValueError:
            return None


def _normalize_fernet_key(raw_key: str) -> bytes:
    """任意の文字列または Fernet キー文字列を 32-byte urlsafe base64 キーに正規化する。"""
    stripped = raw_key.strip()
    if not stripped:
        raise ValueError("暗号化キーが空です。有効な Fernet キーまたは非空の文字列を指定してください。")
    key_bytes = stripped.encode("utf-8")
    try:
        # すでに有効な Fernet キーであればそのまま利用
        Fernet(key_bytes)
        return key_bytes
    except Exception:
        if len(stripped) < 32:
            logger.warning(
                "暗号化キーが短いためセキュリティ強度が低下する可能性があります。Fernet.generate_key() の使用を推奨します。"
            )
        digest = hashlib.sha256(key_bytes).digest()
        return base64.urlsafe_b64encode(digest)


def _build_fernet(raw_key: str) -> Fernet | MultiFernet:
    """単一キーまたはカンマ区切りの複数キー（ローテーション用）から Fernet インスタンスを生成する。"""
    parts = [p for p in (s.strip() for s in raw_key.split(",")) if p]
    if not parts:
        raise ValueError("暗号化キーが空です。")
    if len(parts) == 1:
        return Fernet(_normalize_fernet_key(parts[0]))
    return MultiFernet([Fernet(_normalize_fernet_key(p)) for p in parts])


class LogCipher:
    """メッセージ本文ログを暗号化・復号するためのラッパー（Fernet / AES-128-CBC + HMAC）。"""

    def __init__(
        self,
        key: str | bytes | None = None,
        *,
        key_path: Path | str | None = DEFAULT_KEY_PATH,
    ) -> None:
        if key is not None:
            raw = key.decode("utf-8") if isinstance(key, bytes) else key
            self._fernet: Fernet | MultiFernet = _build_fernet(raw)
        else:
            env_key = os.environ.get("LOG_ENCRYPTION_KEY", "").strip()
            if env_key:
                self._fernet = _build_fernet(env_key)
            elif key_path is not None:
                path = Path(key_path)
                if path.exists():
                    file_text = path.read_text(encoding="utf-8")
                    if not file_text.strip():
                        raise ValueError(
                            f"暗号化キーファイル '{path}' が空です。削除して再生成するか有効なキーを設定してください。"
                        )
                    self._fernet = _build_fernet(file_text)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fernet_key = Fernet.generate_key()
                    try:
                        fd = os.open(
                            path,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                            0o600,
                        )
                    except FileExistsError:
                        file_text = path.read_text(encoding="utf-8")
                        if not file_text.strip():
                            raise ValueError(
                                f"暗号化キーファイル '{path}' が空です。"
                            )
                        self._fernet = _build_fernet(file_text)
                    else:
                        with os.fdopen(fd, "wb") as f:
                            f.write(fernet_key)
                        try:
                            os.chmod(path, 0o600)
                        except OSError:
                            pass
                        self._fernet = Fernet(fernet_key)
            else:
                self._fernet = Fernet(Fernet.generate_key())

    def encrypt(self, plaintext: str) -> bytes:
        compressed = _ZLIB_MAGIC_HEADER + zlib.compress(
            plaintext.encode("utf-8"), level=6
        )
        return self._fernet.encrypt(compressed)

    def decrypt(self, token: bytes) -> str:
        try:
            raw = self._fernet.decrypt(token)
            if raw.startswith(_ZLIB_MAGIC_HEADER):
                decomp = zlib.decompressobj()
                raw = decomp.decompress(
                    raw[len(_ZLIB_MAGIC_HEADER) :], _MAX_DECOMPRESSED_BYTES
                )
                if decomp.unconsumed_tail:
                    raise zlib.error("解凍後のサイズが上限を超えました。")
            return raw.decode("utf-8")
        except (InvalidToken, UnicodeDecodeError, zlib.error) as exc:
            logger.warning("ログの復号に失敗しました (%s)", type(exc).__name__)
            return "<復号失敗>"


@dataclass(frozen=True, slots=True)
class GuildSettings:
    """サーバー単位のプロキシ利用ロール・管理ロール・ログチャンネル設定。"""

    guild_id: int
    proxy_role_ids: tuple[int, ...] = ()
    admin_role_ids: tuple[int, ...] = ()
    log_channel_id: int | None = None
    binjou_channel_ids: tuple[int, ...] = ()
    binjou_probability: float = 5.0
    stage_mod_role_ids: tuple[int, ...] = ()
    self_assignable_role_ids: tuple[int, ...] = ()
    tadocoin_excluded_channel_ids: tuple[int, ...] = ()
    binjou_channels_inverted: bool = False
    tadocoin_excluded_channels_inverted: bool = False
    allow_general_users: bool = True
    tatsu_migration_enabled: bool = True
    fun_command_channel_ids: tuple[int, ...] = ()
    fun_command_channels_inverted: bool = False


def is_fun_command_allowed_in_channel(
    settings: GuildSettings,
    channel: object,
) -> bool:
    """おみくじ・お遊び系コマンドが指定チャンネルで使用可能か判定する。

    - 未設定（fun_command_channel_ids が空）の場合は常に許可。
    - 反転モード OFF（デフォルト）: 選択チャンネル（または配下のスレッド／カテゴリ）のみ許可。
    - 反転モード ON: 選択チャンネル（または配下のスレッド／カテゴリ）を禁止。
    """
    if not settings.fun_command_channel_ids:
        return True
    configured = set(settings.fun_command_channel_ids)
    candidate_ids: set[int] = set()
    ch_id = getattr(channel, "id", None)
    if isinstance(ch_id, int):
        candidate_ids.add(ch_id)
    parent_id = getattr(channel, "parent_id", None)
    if isinstance(parent_id, int):
        candidate_ids.add(parent_id)
    try:
        category_id = getattr(channel, "category_id", None)
    except Exception:
        category_id = None
    if isinstance(category_id, int):
        candidate_ids.add(category_id)
    parent = getattr(channel, "parent", None)
    if parent is not None:
        try:
            parent_cat_id = getattr(parent, "category_id", None)
        except Exception:
            parent_cat_id = None
        if isinstance(parent_cat_id, int):
            candidate_ids.add(parent_cat_id)
    is_listed = bool(candidate_ids & configured)
    return (not is_listed) if settings.fun_command_channels_inverted else is_listed


def is_guild_bot_admin(
    user: object,
    storage: ProxyStorage | None,
    guild_id: int | None,
) -> bool:
    """Bot の管理者（OWNER / Administrator / 設定済み管理ロール）か判定する。"""
    if getattr(user, "id", None) == get_owner_user_id():
        return True
    perms = getattr(user, "guild_permissions", None)
    if getattr(perms, "administrator", False) is True:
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


def is_user_allowed_in_guild(
    user: object,
    storage: ProxyStorage | None,
    guild_id: int | None,
) -> bool:
    """一般ユーザー制限が有効な場合に、管理者以外を拒否する判定。"""
    if storage is None or guild_id is None:
        return True
    if getattr(storage, "is_closed", False):
        return False
    settings = storage.get_guild_settings(guild_id)
    if getattr(storage, "is_closed", False):
        return False
    if settings.allow_general_users:
        return True
    return is_guild_bot_admin(user, storage, guild_id)


@dataclass(frozen=True, slots=True)
class RouletteRecord:
    """ルーレット本体レコード。"""

    id: int
    guild_id: int
    channel_id: int
    message_id: int
    owner_id: int
    title: str
    max_per_user: int
    max_length: int
    deadline_ts: int
    description: str
    status: str  # "open", "waiting_start"


@dataclass(frozen=True, slots=True)
class RouletteCandidateRecord:
    """ルーレット候補レコード。"""

    id: int
    roulette_id: int
    user_id: int
    text: str


@dataclass(frozen=True, slots=True)
class BumpNotifySettings:
    """サーバー単位の Bump/Up 通知設定。"""

    guild_id: int
    channel_id: int | None = None
    role_id: int | None = None
    bump_enabled: bool = True
    up_enabled: bool = True
    bump_delay_minutes: int = DEFAULT_BUMP_DELAY_MINUTES
    up_delay_minutes: int = DEFAULT_UP_DELAY_MINUTES
    bump_bot_id: int = DEFAULT_DISBOARD_BOT_ID
    up_bot_id: int = DEFAULT_DISSOKU_BOT_ID
    dicoall_enabled: bool = True
    dcafe_enabled: bool = True
    dicoall_delay_minutes: int = DEFAULT_DICOALL_DELAY_MINUTES
    dcafe_delay_minutes: int = DEFAULT_DCAFE_DELAY_MINUTES
    dicoall_bot_id: int = DEFAULT_DICOALL_BOT_ID
    dcafe_bot_id: int = DEFAULT_DCAFE_BOT_ID


@dataclass(frozen=True, slots=True)
class BumpReminderRecord:
    """永続化された Bump/Up リマインダーレコード。"""

    guild_id: int
    command_type: str
    channel_id: int
    user_id: int
    notify_at: float
    created_at: float


@dataclass(frozen=True, slots=True)
class ProxyEditRecord:
    """復号済みのプロキシメッセージ編集履歴レコード。"""

    proxy_msg_id: int
    old_content: str
    new_content: str
    edited_at: str


@dataclass(frozen=True, slots=True)
class ProxyMessageRecord:
    """復号済みのプロキシ送信履歴レコード。"""

    proxy_msg_id: int
    guild_id: int
    channel_id: int
    author_id: int
    reply_target_id: int | None
    content: str
    created_at: str
    edited_at: str | None
    is_deleted: bool
    deleted_at: str | None


_SHARED_BACKUP_IO_LOCKS: dict[Path, threading.Lock] = {}
_SHARED_BACKUP_IO_LOCKS_GUARD = threading.Lock()


def _get_shared_backup_io_lock(path: Path | None) -> threading.Lock:
    if path is None:
        return threading.Lock()
    resolved = path.resolve()
    with _SHARED_BACKUP_IO_LOCKS_GUARD:
        lock = _SHARED_BACKUP_IO_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _SHARED_BACKUP_IO_LOCKS[resolved] = lock
        return lock


class ProxyStorage:
    """1GB RAM 環境向けに最適化された SQLite ベースの永続化ストア。"""

    def __init__(
        self,
        db_path: Path | str = DEFAULT_DB_PATH,
        *,
        cipher: LogCipher | None = None,
        max_records: int = DEFAULT_MAX_RECORDS,
        role_backup_path: Path | str | None = None,
    ) -> None:
        self._db_path_str = str(db_path)
        self._is_memory = self._db_path_str == ":memory:"
        if not self._is_memory:
            Path(self._db_path_str).parent.mkdir(parents=True, exist_ok=True)

        if role_backup_path is not None:
            self._role_backup_path: Path | None = Path(role_backup_path)
        elif not self._is_memory:
            self._role_backup_path = (
                Path(self._db_path_str).parent / "role_toggle_backup.json"
            )
        else:
            self._role_backup_path = None

        self._cipher = cipher or LogCipher(
            key_path=None if self._is_memory else DEFAULT_KEY_PATH
        )
        self._max_records = max_records
        self._write_ops_since_trim = 0
        self._guild_settings_cache: dict[int, GuildSettings] = {}
        self._bump_settings_cache: dict[int, BumpNotifySettings] = {}
        self._lock = threading.Lock()
        self._backup_io_lock = _get_shared_backup_io_lock(self._role_backup_path)
        self._closed = False
        self._conn = sqlite3.connect(self._db_path_str, check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        try:
            self._init_schema()
            self._auto_restore_role_backup_if_empty()
            if not self._is_memory:
                self.snapshot_role_toggle_backup()
        except BaseException:
            self._conn.close()
            raise

    @contextmanager
    def _immediate_tx_locked(self) -> Iterator[None]:
        """`self._lock` 保持下で SQLite の BEGIN IMMEDIATE トランザクションを実行する。"""
        if self._conn.in_transaction:
            logger.warning("想定外の残留トランザクションを検出したためロールバックします。")
            self._conn.rollback()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        else:
            if self._conn.in_transaction:
                self._conn.commit()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA foreign_keys = ON;")
            cur.execute("PRAGMA busy_timeout = 10000;")
            if not self._is_memory:
                cur.execute("PRAGMA journal_mode=WAL;")
                cur.execute("PRAGMA synchronous=NORMAL;")
            # メモリキャッシュ上限を約 2MB に制限
            cur.execute("PRAGMA cache_size=-2000;")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS proxy_messages (
                    proxy_msg_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    author_id INTEGER NOT NULL,
                    reply_target_id INTEGER,
                    content_enc BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    edited_at TEXT,
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_proxy_reply_target
                ON proxy_messages(reply_target_id)
                WHERE reply_target_id IS NOT NULL;
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_proxy_deleted
                ON proxy_messages(guild_id, is_deleted, deleted_at DESC);
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_proxy_created_at
                ON proxy_messages(created_at ASC, proxy_msg_id ASC);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id INTEGER PRIMARY KEY,
                    proxy_role_ids TEXT NOT NULL DEFAULT '[]',
                    admin_role_ids TEXT NOT NULL DEFAULT '[]',
                    log_channel_id INTEGER,
                    binjou_channel_ids TEXT NOT NULL DEFAULT '[]',
                    binjou_probability REAL NOT NULL DEFAULT 5.0,
                    stage_mod_role_ids TEXT NOT NULL DEFAULT '[]',
                    self_assignable_role_ids TEXT NOT NULL DEFAULT '[]',
                    tadocoin_excluded_channel_ids TEXT NOT NULL DEFAULT '[]'
                );
                """
            )
            # 既存 DB 向けマイグレーション: カラムがなければ追加
            cols = {
                r["name"]
                for r in cur.execute("PRAGMA table_info(guild_settings)").fetchall()
            }
            if "log_channel_id" not in cols:
                cur.execute("ALTER TABLE guild_settings ADD COLUMN log_channel_id INTEGER;")
            if "binjou_channel_ids" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN binjou_channel_ids TEXT NOT NULL DEFAULT '[]';"
                )
            if "binjou_probability" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN binjou_probability REAL NOT NULL DEFAULT 5.0;"
                )
            if "stage_mod_role_ids" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN stage_mod_role_ids TEXT NOT NULL DEFAULT '[]';"
                )
            if "self_assignable_role_ids" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN self_assignable_role_ids TEXT NOT NULL DEFAULT '[]';"
                )
            if "tadocoin_excluded_channel_ids" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN tadocoin_excluded_channel_ids TEXT NOT NULL DEFAULT '[]';"
                )
            if "binjou_channels_inverted" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN binjou_channels_inverted INTEGER NOT NULL DEFAULT 0;"
                )
            if "tadocoin_excluded_channels_inverted" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN tadocoin_excluded_channels_inverted INTEGER NOT NULL DEFAULT 0;"
                )
            if "allow_general_users" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN allow_general_users INTEGER NOT NULL DEFAULT 1;"
                )
            if "tatsu_migration_enabled" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN tatsu_migration_enabled INTEGER NOT NULL DEFAULT 1;"
                )
            if "fun_command_channel_ids" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN fun_command_channel_ids TEXT NOT NULL DEFAULT '[]';"
                )
            if "fun_command_channels_inverted" not in cols:
                cur.execute(
                    "ALTER TABLE guild_settings ADD COLUMN fun_command_channels_inverted INTEGER NOT NULL DEFAULT 0;"
                )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tatsu_migrations (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    tatsu_points INTEGER NOT NULL,
                    tadocoin_granted INTEGER NOT NULL,
                    migrated_at TEXT NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                );
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_toggleable_roles (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, user_id, role_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS self_role_purchase_prices (
                    guild_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    price INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, role_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_purchased_roles (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    price_paid INTEGER NOT NULL DEFAULT 0,
                    purchased_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (guild_id, user_id, role_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tadocoin_balances (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    balance INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, user_id)
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tadocoin_leaderboard
                ON tadocoin_balances(guild_id, balance DESC);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS shinkei_records (
                    guild_id INTEGER NOT NULL,
                    difficulty TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    best_time_sec REAL NOT NULL,
                    moves INTEGER NOT NULL,
                    achieved_at TEXT NOT NULL,
                    PRIMARY KEY (guild_id, difficulty, user_id)
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_shinkei_best_time
                ON shinkei_records(guild_id, difficulty, best_time_sec ASC);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sub_role_plans (
                    guild_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    weekly_cost INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, role_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_role_subscriptions (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    next_billing_ts INTEGER NOT NULL,
                    notify_muted INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, user_id, role_id)
                );
                """
            )
            sub_cols = {
                r["name"]
                for r in cur.execute(
                    "PRAGMA table_info(user_role_subscriptions)"
                ).fetchall()
            }
            if "notify_muted" not in sub_cols:
                cur.execute(
                    "ALTER TABLE user_role_subscriptions ADD COLUMN notify_muted INTEGER NOT NULL DEFAULT 0;"
                )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_sub_due
                ON user_role_subscriptions(next_billing_ts);
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_sub_muted_user
                ON user_role_subscriptions(user_id)
                WHERE notify_muted = 1;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS proxy_edit_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proxy_msg_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    old_content_enc BLOB NOT NULL,
                    new_content_enc BLOB NOT NULL,
                    edited_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_edit_history_msg
                ON proxy_edit_history(proxy_msg_id, id DESC);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS omikuji_history (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    drawn_date TEXT NOT NULL,
                    result_name TEXT NOT NULL,
                    drawn_at TEXT NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS roulettes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL DEFAULT 0,
                    owner_id INTEGER NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    max_per_user INTEGER NOT NULL,
                    max_length INTEGER NOT NULL,
                    deadline_ts INTEGER NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open'
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS roulette_candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    roulette_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    FOREIGN KEY (roulette_id) REFERENCES roulettes(id) ON DELETE CASCADE
                );
                """
            )
            r_cols = {
                r["name"]
                for r in cur.execute("PRAGMA table_info(roulettes)").fetchall()
            }
            if "title" not in r_cols:
                cur.execute("ALTER TABLE roulettes ADD COLUMN title TEXT NOT NULL DEFAULT '';")
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS bump_notify_settings (
                    guild_id INTEGER PRIMARY KEY,
                    channel_id INTEGER,
                    role_id INTEGER,
                    bump_enabled INTEGER NOT NULL DEFAULT 1,
                    up_enabled INTEGER NOT NULL DEFAULT 1,
                    bump_delay_minutes INTEGER NOT NULL DEFAULT {DEFAULT_BUMP_DELAY_MINUTES},
                    up_delay_minutes INTEGER NOT NULL DEFAULT {DEFAULT_UP_DELAY_MINUTES},
                    bump_bot_id INTEGER NOT NULL DEFAULT {DEFAULT_DISBOARD_BOT_ID},
                    up_bot_id INTEGER NOT NULL DEFAULT {DEFAULT_DISSOKU_BOT_ID},
                    dicoall_enabled INTEGER NOT NULL DEFAULT 1,
                    dcafe_enabled INTEGER NOT NULL DEFAULT 1,
                    dicoall_delay_minutes INTEGER NOT NULL DEFAULT {DEFAULT_DICOALL_DELAY_MINUTES},
                    dcafe_delay_minutes INTEGER NOT NULL DEFAULT {DEFAULT_DCAFE_DELAY_MINUTES},
                    dicoall_bot_id INTEGER NOT NULL DEFAULT {DEFAULT_DICOALL_BOT_ID},
                    dcafe_bot_id INTEGER NOT NULL DEFAULT {DEFAULT_DCAFE_BOT_ID}
                );
                """
            )
            bump_cols = {
                row[1]
                for row in cur.execute("PRAGMA table_info(bump_notify_settings);").fetchall()
            }
            if "role_id" not in bump_cols:
                cur.execute(
                    "ALTER TABLE bump_notify_settings ADD COLUMN role_id INTEGER;"
                )
            for col_name, col_def in (
                ("dicoall_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("dcafe_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("dicoall_delay_minutes", f"INTEGER NOT NULL DEFAULT {DEFAULT_DICOALL_DELAY_MINUTES}"),
                ("dcafe_delay_minutes", f"INTEGER NOT NULL DEFAULT {DEFAULT_DCAFE_DELAY_MINUTES}"),
                ("dicoall_bot_id", f"INTEGER NOT NULL DEFAULT {DEFAULT_DICOALL_BOT_ID}"),
                ("dcafe_bot_id", f"INTEGER NOT NULL DEFAULT {DEFAULT_DCAFE_BOT_ID}"),
            ):
                if col_name not in bump_cols:
                    cur.execute(
                        f"ALTER TABLE bump_notify_settings ADD COLUMN {col_name} {col_def};"
                    )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bump_reminders (
                    guild_id INTEGER NOT NULL,
                    command_type TEXT NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    notify_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (guild_id, command_type)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bump_notify_last_notified (
                    guild_id INTEGER NOT NULL,
                    command_type TEXT NOT NULL,
                    notified_at REAL NOT NULL,
                    PRIMARY KEY (guild_id, command_type)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bump_rta_records (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    best_seconds REAL NOT NULL,
                    best_command_type TEXT NOT NULL,
                    rta_count INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_media_traffic (
                    date_jst TEXT PRIMARY KEY,
                    total_bytes INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS proxy_launchers (
                    channel_id INTEGER PRIMARY KEY,
                    message_id INTEGER NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS game_escrows (
                    escrow_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    amount INTEGER NOT NULL,
                    game_type TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_cooldowns (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    action_key TEXT NOT NULL,
                    until_ts REAL NOT NULL,
                    last_reward INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (guild_id, user_id, action_key)
                );
                """
            )
            self._enforce_record_limit_locked(force=True)
            self._conn.commit()

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    # --- 日次メディア通信量 ---

    def get_daily_media_traffic(self, date_jst: str | None = None) -> int:
        """指定日（JST YYYY-MM-DD、省略時は本日）の累計メディア通信量（バイト）を返す。"""
        target_date = date_jst or _now_jst_str()[:10]
        with self._lock:
            if self._closed:
                return 0
            row = self._conn.execute(
                "SELECT total_bytes FROM daily_media_traffic WHERE date_jst = ?",
                (target_date,),
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def add_daily_media_traffic(
        self, bytes_count: int, date_jst: str | None = None
    ) -> int:
        """指定日（JST YYYY-MM-DD、省略時は本日）の累計メディア通信量を加算し、更新後の値を返す。"""
        target_date = date_jst or _now_jst_str()[:10]
        added = max(0, int(bytes_count))
        with self._lock:
            if self._closed:
                return 0
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT total_bytes FROM daily_media_traffic WHERE date_jst = ?",
                    (target_date,),
                ).fetchone()
                current = int(row[0]) if row is not None else 0
                new_total = min(_SQLITE_INT64_MAX, current + added)
                self._conn.execute(
                    """
                    INSERT INTO daily_media_traffic (date_jst, total_bytes)
                    VALUES (?, ?)
                    ON CONFLICT(date_jst) DO UPDATE SET
                        total_bytes = excluded.total_bytes
                    """,
                    (target_date, new_total),
                )
                return new_total

    def try_reserve_daily_media_traffic(
        self,
        byte_count: int,
        daily_limit: int,
        date_jst: str | None = None,
    ) -> tuple[bool, int]:
        """指定日（JST YYYY-MM-DD、省略時は本日）のメディア通信量枠を原子的に予約する。"""
        target_date = date_jst or _now_jst_str()[:10]
        reserve = max(0, int(byte_count))
        limit = max(0, int(daily_limit))
        with self._lock:
            if self._closed:
                return (False, 0)
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT total_bytes FROM daily_media_traffic WHERE date_jst = ?",
                    (target_date,),
                ).fetchone()
                current = int(row[0]) if row is not None else 0
                if current + reserve > limit:
                    return False, current
                new_total = min(_SQLITE_INT64_MAX, current + reserve)
                self._conn.execute(
                    """
                    INSERT INTO daily_media_traffic (date_jst, total_bytes)
                    VALUES (?, ?)
                    ON CONFLICT(date_jst) DO UPDATE SET
                        total_bytes = excluded.total_bytes
                    """,
                    (target_date, new_total),
                )
                return True, new_total

    def adjust_daily_media_traffic(
        self, delta: int, date_jst: str | None = None
    ) -> int:
        """指定日（JST YYYY-MM-DD、省略時は本日）の累計メディア通信量を原子的に増減（下限0）する。"""
        target_date = date_jst or _now_jst_str()[:10]
        diff = int(delta)
        with self._lock:
            if self._closed:
                return 0
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT total_bytes FROM daily_media_traffic WHERE date_jst = ?",
                    (target_date,),
                ).fetchone()
                current = int(row[0]) if row is not None else 0
                new_total = max(0, min(_SQLITE_INT64_MAX, current + diff))
                self._conn.execute(
                    """
                    INSERT INTO daily_media_traffic (date_jst, total_bytes)
                    VALUES (?, ?)
                    ON CONFLICT(date_jst) DO UPDATE SET
                        total_bytes = excluded.total_bytes
                    """,
                    (target_date, new_total),
                )
                return new_total

    # --- ギルド設定 ---

    def get_guild_settings(self, guild_id: int) -> GuildSettings:
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            return self._get_guild_settings_locked(guild_id)

    def _get_guild_settings_locked(self, guild_id: int) -> GuildSettings:
        cached = self._guild_settings_cache.get(guild_id)
        if cached is not None:
            return cached
        row = self._conn.execute(
            "SELECT proxy_role_ids, admin_role_ids, log_channel_id, binjou_channel_ids, binjou_probability, stage_mod_role_ids, self_assignable_role_ids, tadocoin_excluded_channel_ids, binjou_channels_inverted, tadocoin_excluded_channels_inverted, allow_general_users, tatsu_migration_enabled, fun_command_channel_ids, fun_command_channels_inverted FROM guild_settings WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()
        if row is None:
            result = GuildSettings(guild_id=guild_id)
            if len(self._guild_settings_cache) >= 2000:
                self._guild_settings_cache.clear()
            self._guild_settings_cache[guild_id] = result
            return result
        try:
            proxy_ids = tuple(int(r) for r in json.loads(row["proxy_role_ids"]))
        except (ValueError, TypeError):
            proxy_ids = ()
        try:
            admin_ids = tuple(int(r) for r in json.loads(row["admin_role_ids"]))
        except (ValueError, TypeError):
            admin_ids = ()
        log_channel_id = int(row["log_channel_id"]) if row["log_channel_id"] is not None else None
        try:
            binjou_ids = tuple(int(c) for c in json.loads(row["binjou_channel_ids"]))
        except (ValueError, TypeError):
            binjou_ids = ()
        try:
            binjou_prob = float(row["binjou_probability"])
        except (ValueError, TypeError):
            binjou_prob = 5.0
        try:
            stage_mod_ids = tuple(int(r) for r in json.loads(row["stage_mod_role_ids"]))
        except (ValueError, TypeError):
            stage_mod_ids = ()
        try:
            self_assignable_ids = tuple(
                int(r) for r in json.loads(row["self_assignable_role_ids"])
            )
        except (ValueError, TypeError):
            self_assignable_ids = ()
        try:
            tadocoin_excluded_ids = tuple(
                int(c) for c in json.loads(row["tadocoin_excluded_channel_ids"])
            )
        except (ValueError, TypeError):
            tadocoin_excluded_ids = ()
        try:
            fun_command_ids = tuple(
                int(c) for c in json.loads(row["fun_command_channel_ids"])
            )
        except (ValueError, TypeError):
            fun_command_ids = ()
        result = GuildSettings(
            guild_id=guild_id,
            proxy_role_ids=proxy_ids,
            admin_role_ids=admin_ids,
            log_channel_id=log_channel_id,
            binjou_channel_ids=binjou_ids,
            binjou_probability=binjou_prob,
            stage_mod_role_ids=stage_mod_ids,
            self_assignable_role_ids=self_assignable_ids,
            tadocoin_excluded_channel_ids=tadocoin_excluded_ids,
            binjou_channels_inverted=bool(row["binjou_channels_inverted"]),
            tadocoin_excluded_channels_inverted=bool(
                row["tadocoin_excluded_channels_inverted"]
            ),
            allow_general_users=bool(row["allow_general_users"]),
            tatsu_migration_enabled=bool(row["tatsu_migration_enabled"]),
            fun_command_channel_ids=fun_command_ids,
            fun_command_channels_inverted=bool(row["fun_command_channels_inverted"]),
        )
        if len(self._guild_settings_cache) >= 2000:
            self._guild_settings_cache.clear()
        self._guild_settings_cache[guild_id] = result
        return result

    def _invalidate_guild_settings_locked(self, guild_id: int) -> None:
        self._guild_settings_cache.pop(guild_id, None)

    def set_log_channel(
        self, guild_id: int, channel_id: int | None
    ) -> GuildSettings:
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, log_channel_id)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET log_channel_id = excluded.log_channel_id
                    """,
                    (guild_id, channel_id),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_allow_general_users(
        self, guild_id: int, allow: bool
    ) -> GuildSettings:
        val = 1 if allow else 0
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, allow_general_users)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET allow_general_users = excluded.allow_general_users
                    """,
                    (guild_id, val),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_tatsu_migration_enabled(
        self, guild_id: int, enabled: bool
    ) -> GuildSettings:
        val = 1 if enabled else 0
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, tatsu_migration_enabled)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET tatsu_migration_enabled = excluded.tatsu_migration_enabled
                    """,
                    (guild_id, val),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def has_tatsu_migrated(self, guild_id: int, user_id: int) -> bool:
        """ユーザーが既に Tatsu ポイント移行を実行済みか返す。"""
        with self._lock:
            if self._closed:
                return False
            row = self._conn.execute(
                "SELECT 1 FROM tatsu_migrations WHERE guild_id = ? AND user_id = ? LIMIT 1",
                (guild_id, user_id),
            ).fetchone()
        return row is not None

    def get_tatsu_migration(
        self, guild_id: int, user_id: int
    ) -> tuple[int, int, str] | None:
        """ユーザーの Tatsu ポイント移行履歴 (tatsu_points, tadocoin_granted, migrated_at) を返す。"""
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT tatsu_points, tadocoin_granted, migrated_at FROM tatsu_migrations WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        if row is None:
            return None
        return (
            int(row["tatsu_points"]),
            int(row["tadocoin_granted"]),
            str(row["migrated_at"]),
        )

    def try_complete_tatsu_migration(
        self,
        guild_id: int,
        user_id: int,
        tatsu_points: int,
        *,
        multiplier: int = 15,
    ) -> tuple[bool, int, int]:
        """未移行であれば移行履歴の記録とタドコイン加算を原子的に実行する。

        Returns:
            (success, granted_tadocoin, new_balance)
        """
        pts = min(_SQLITE_INT64_MAX, int(tatsu_points))
        if pts <= 0 or multiplier <= 0:
            with self._lock:
                if self._closed:
                    return (False, 0, 0)
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                return (False, 0, int(row["balance"]) if row is not None else 0)
        granted = min(_SQLITE_INT64_MAX, pts * int(multiplier))
        now_str = _now_jst_str()
        with self._lock:
            if self._closed:
                return (False, 0, 0)
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO tatsu_migrations
                        (guild_id, user_id, tatsu_points, tadocoin_granted, migrated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (guild_id, user_id, pts, granted, now_str),
                )
                if (cur.rowcount or 0) == 0:
                    row_bal = self._conn.execute(
                        "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                        (guild_id, user_id),
                    ).fetchone()
                    current_bal = int(row_bal["balance"]) if row_bal is not None else 0
                    return (False, 0, current_bal)

                row_cur = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current_bal = int(row_cur["balance"]) if row_cur is not None else 0
                new_bal = max(0, min(_SQLITE_INT64_MAX, current_bal + granted))
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_bal),
                )
        return (True, granted, new_bal)

    def set_proxy_roles(self, guild_id: int, role_ids: list[int]) -> GuildSettings:
        serialized = json.dumps(sorted(set(int(r) for r in role_ids)))
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, proxy_role_ids)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET proxy_role_ids = excluded.proxy_role_ids
                    """,
                    (guild_id, serialized),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_admin_roles(self, guild_id: int, role_ids: list[int]) -> GuildSettings:
        serialized = json.dumps(sorted(set(int(r) for r in role_ids)))
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, admin_role_ids)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET admin_role_ids = excluded.admin_role_ids
                    """,
                    (guild_id, serialized),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_binjou_channels(self, guild_id: int, channel_ids: list[int]) -> GuildSettings:
        serialized = json.dumps(sorted(set(int(c) for c in channel_ids)))
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, binjou_channel_ids)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET binjou_channel_ids = excluded.binjou_channel_ids
                    """,
                    (guild_id, serialized),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_binjou_probability(self, guild_id: int, probability: float) -> GuildSettings:
        val = float(probability)
        if not math.isfinite(val):
            raise ValueError("binjou_probability must be a finite number")
        clamped = max(0.0, min(100.0, val))
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, binjou_probability)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET binjou_probability = excluded.binjou_probability
                    """,
                    (guild_id, clamped),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_stage_mod_roles(self, guild_id: int, role_ids: list[int]) -> GuildSettings:
        serialized = json.dumps(sorted(set(int(r) for r in role_ids)))
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, stage_mod_role_ids)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET stage_mod_role_ids = excluded.stage_mod_role_ids
                    """,
                    (guild_id, serialized),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_self_assignable_roles(self, guild_id: int, role_ids: list[int]) -> GuildSettings:
        normalized_ids = sorted(set(int(r) for r in role_ids))
        serialized = json.dumps(normalized_ids)
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            try:
                with self._immediate_tx_locked():
                    self._conn.execute(
                        """
                        INSERT INTO guild_settings (guild_id, self_assignable_role_ids)
                        VALUES (?, ?)
                        ON CONFLICT(guild_id) DO UPDATE SET self_assignable_role_ids = excluded.self_assignable_role_ids
                        """,
                        (guild_id, serialized),
                    )
                    # 付け外し可能ロールから外されたロールの買い切り価格が残留しないよう連動削除する
                    if normalized_ids:
                        placeholders = ",".join("?" for _ in normalized_ids)
                        self._conn.execute(
                            f"DELETE FROM self_role_purchase_prices WHERE guild_id = ? AND role_id NOT IN ({placeholders})",
                            (guild_id, *normalized_ids),
                        )
                    else:
                        self._conn.execute(
                            "DELETE FROM self_role_purchase_prices WHERE guild_id = ?",
                            (guild_id,),
                        )
            finally:
                self._invalidate_guild_settings_locked(guild_id)
            self._sync_role_toggle_backup_locked(
                overwrite_guild_settings_id=guild_id,
                overwrite_purchase_prices_guild_id=guild_id,
            )
            return self._get_guild_settings_locked(guild_id)

    def get_user_toggleable_roles(self, guild_id: int, user_id: int) -> set[int]:
        with self._lock:
            if self._closed:
                return set()
            rows = self._conn.execute(
                "SELECT role_id FROM user_toggleable_roles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchall()
        return {int(row["role_id"]) for row in rows}

    def record_user_toggleable_roles(
        self, guild_id: int, user_id: int, role_ids: list[int] | set[int]
    ) -> bool:
        if not role_ids:
            return True
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                cur = self._conn.executemany(
                    """
                    INSERT OR IGNORE INTO user_toggleable_roles (guild_id, user_id, role_id)
                    VALUES (?, ?, ?)
                    """,
                    [(guild_id, user_id, int(rid)) for rid in role_ids],
                )
                inserted = cur.rowcount
            if inserted:
                self._sync_role_toggle_backup_locked()
            return True

    def remove_user_toggleable_roles(
        self, guild_id: int, user_id: int, role_ids: list[int] | set[int]
    ) -> None:
        target_ids = sorted({int(rid) for rid in role_ids})
        if not target_ids:
            return
        with self._lock:
            if self._closed:
                return
            placeholders = ",".join("?" for _ in target_ids)
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    f"""
                    DELETE FROM user_toggleable_roles
                    WHERE guild_id = ? AND user_id = ? AND role_id IN ({placeholders})
                    """,
                    (guild_id, user_id, *target_ids),
                )
                deleted = cur.rowcount or 0
            if deleted > 0:
                self._sync_role_toggle_backup_locked(
                    overwrite_user_key=(guild_id, user_id)
                )

    def clear_user_toggleable_roles(self, guild_id: int, user_id: int) -> int:
        """指定ユーザーのロール付け外し履歴を DB と非暗号化バックアップから全消去する。"""
        with self._lock:
            if self._closed:
                return 0
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    """
                    DELETE FROM user_toggleable_roles
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (guild_id, user_id),
                )
                deleted = cur.rowcount or 0
            # DB が 0 件でもバックアップ JSON 側に残存している可能性があるため必ず同期削除する
            self._sync_role_toggle_backup_locked(
                overwrite_user_key=(guild_id, user_id)
            )
            return deleted

    def snapshot_role_toggle_backup(
        self,
        *,
        date_jst: str | None = None,
        retention_days: int = 14,
    ) -> Path | None:
        """非暗号化ロールバックアップを日次スナップショットとしてコピーし、最大 retention_days 日分保持する。"""
        if self._role_backup_path is None or self._is_memory:
            return None
        target_date = date_jst or _now_jst_str()[:10]
        keep_count = max(1, int(retention_days))
        backup_dir = self._role_backup_path.parent / "role_toggle_backups"
        snapshot_path = backup_dir / f"role_toggle_backup_{target_date}.json"
        tmp_path = backup_dir / f"role_toggle_backup_{target_date}.{uuid.uuid4().hex[:8]}.tmp"

        with self._lock:
            if self._closed:
                return None
        with self._backup_io_lock:
            if self._closed or not self._role_backup_path.exists():
                return None
            try:
                src_mtime = self._role_backup_path.stat().st_mtime
                if (
                    snapshot_path.exists()
                    and snapshot_path.stat().st_mtime >= src_mtime
                ):
                    self._prune_role_backup_snapshots_locked(backup_dir, keep_count)
                    return snapshot_path
                raw_bytes = self._role_backup_path.read_bytes()
                backup_dir.mkdir(parents=True, exist_ok=True)
                tmp_path.write_bytes(raw_bytes)
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                os.replace(tmp_path, snapshot_path)
            except OSError as exc:
                logger.warning("日次ロールバックアップのスナップショット作成に失敗しました: %s", exc)
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass
                return None

            self._prune_role_backup_snapshots_locked(backup_dir, keep_count)
            return snapshot_path

    def _prune_role_backup_snapshots_locked(
        self, backup_dir: Path, keep_count: int
    ) -> None:
        """日次スナップショットが keep_count 件を超えた場合、古いファイルから削除する。"""
        if not backup_dir.is_dir():
            return
        dated_files: list[Path] = []
        for entry in backup_dir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if name.startswith("role_toggle_backup_") and name.endswith(".json"):
                date_part = name[len("role_toggle_backup_") : -len(".json")]
                if len(date_part) == 10 and date_part[4] == "-" and date_part[7] == "-":
                    dated_files.append(entry)
        dated_files.sort(key=lambda p: p.name, reverse=True)
        for old_file in dated_files[keep_count:]:
            try:
                old_file.unlink()
            except OSError as exc:
                logger.warning("古い日次ロールバックアップの削除に失敗しました (%s): %s", old_file.name, exc)

    def set_self_role_purchase_price(
        self, guild_id: int, role_id: int, price: int
    ) -> None:
        """付け外し可能ロールの非所持時買い切り購入価格を設定（0以下で解除）する。"""
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                if price <= 0:
                    self._conn.execute(
                        "DELETE FROM self_role_purchase_prices WHERE guild_id = ? AND role_id = ?",
                        (guild_id, int(role_id)),
                    )
                else:
                    clamped_price = min(_SQLITE_INT64_MAX, int(price))
                    self._conn.execute(
                        """
                        INSERT INTO self_role_purchase_prices (guild_id, role_id, price)
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, role_id) DO UPDATE SET price = excluded.price
                        """,
                        (guild_id, int(role_id), clamped_price),
                    )
            self._sync_role_toggle_backup_locked(
                overwrite_purchase_prices_guild_id=guild_id
            )

    def get_self_role_purchase_prices(self, guild_id: int) -> dict[int, int]:
        """サーバーに設定された買い切りロールの価格一覧 {role_id: price} を返す。"""
        with self._lock:
            if self._closed:
                return {}
            rows = self._conn.execute(
                "SELECT role_id, price FROM self_role_purchase_prices WHERE guild_id = ? ORDER BY price ASC, role_id ASC",
                (guild_id,),
            ).fetchall()
        return {int(r["role_id"]): int(r["price"]) for r in rows}

    def get_user_purchased_roles(self, guild_id: int, user_id: int) -> set[int]:
        """ユーザーが買い切り購入したロール ID 集合を返す。"""
        with self._lock:
            if self._closed:
                return set()
            rows = self._conn.execute(
                "SELECT role_id FROM user_purchased_roles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchall()
        return {int(r["role_id"]) for r in rows}

    def record_user_purchased_role(
        self, guild_id: int, user_id: int, role_id: int, price_paid: int = 0
    ) -> None:
        """ユーザーの買い切りロール購入履歴を記録する。"""
        now_str = _now_jst_str()
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO user_purchased_roles (guild_id, user_id, role_id, price_paid, purchased_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (guild_id, user_id, int(role_id), max(0, min(_SQLITE_INT64_MAX, int(price_paid))), now_str),
                )
                inserted = cur.rowcount or 0
            if inserted > 0:
                self._sync_role_toggle_backup_locked()

    def complete_one_time_role_purchase(
        self,
        guild_id: int,
        user_id: int,
        role_id: int,
        *,
        price_paid: int = 0,
        unsubscribe_sub: bool = False,
        escrow_id: str | None = None,
    ) -> bool:
        """買い切りロール購入の確定（購入履歴記録・旧サブスク解除・エスクロー削除）を単一トランザクションで原子的に実行する。"""
        now_str = _now_jst_str()
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                escrow_row = None
                if escrow_id:
                    escrow_row = self._conn.execute(
                        "SELECT amount FROM game_escrows WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                        (escrow_id, guild_id, user_id),
                    ).fetchone()
                    if escrow_row is None:
                        return False
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO user_purchased_roles (guild_id, user_id, role_id, price_paid, purchased_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (guild_id, user_id, int(role_id), max(0, min(_SQLITE_INT64_MAX, int(price_paid))), now_str),
                )
                inserted = cur.rowcount or 0
                if unsubscribe_sub:
                    self._conn.execute(
                        "DELETE FROM user_role_subscriptions WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                        (guild_id, user_id, int(role_id)),
                    )
                if escrow_id and escrow_row is not None:
                    existing_amount = int(escrow_row["amount"])
                    deduct_val = int(price_paid)
                    if deduct_val > 0 and existing_amount > deduct_val:
                        self._conn.execute(
                            "UPDATE game_escrows SET amount = amount - ? WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                            (deduct_val, escrow_id, guild_id, user_id),
                        )
                    else:
                        self._conn.execute(
                            "DELETE FROM game_escrows WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                            (escrow_id, guild_id, user_id),
                        )
            if inserted > 0:
                self._sync_role_toggle_backup_locked()
            return True

    def get_role_backup_guild_role_ids(self, guild_id: int) -> set[int]:
        """非暗号化ロールバックアップから指定サーバーで参照されている全ロールIDをスレッド安全に取得する。"""
        role_ids: set[int] = set()
        with self._backup_io_lock:
            raw_backup = self._load_role_backup_raw()
        g_entry = raw_backup.get("guilds", {}).get(str(guild_id), {})
        if not isinstance(g_entry, dict):
            return role_ids
        raw_self_list = g_entry.get("self_assignable_role_ids", [])
        for raw_id in raw_self_list if isinstance(raw_self_list, list) else ():
            try:
                role_ids.add(int(raw_id))
            except (ValueError, TypeError):
                continue
        for section in ("users", "purchased_users"):
            sec_map = g_entry.get(section)
            if not isinstance(sec_map, dict):
                continue
            for raw_rids in sec_map.values():
                if isinstance(raw_rids, list):
                    for raw_id in raw_rids:
                        try:
                            role_ids.add(int(raw_id))
                        except (ValueError, TypeError):
                            continue
        return role_ids

    def _load_role_backup_raw(self) -> dict[str, dict]:
        if self._role_backup_path is None or not self._role_backup_path.exists():
            return {"guilds": {}}
        try:
            data = json.loads(self._role_backup_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("guilds"), dict):
                return data
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("非暗号化ロールバックアップの読み込みに失敗しました: %s", exc)
        return {"guilds": {}}

    def _sync_role_toggle_backup_locked(
        self,
        *,
        overwrite_guild_settings_id: int | None = None,
        overwrite_user_key: tuple[int, int] | None = None,
        overwrite_purchase_prices_guild_id: int | None = None,
    ) -> None:
        """ロール付け外し設定・買い切り価格設定・ユーザー履歴を非暗号化 JSON に同期する。"""
        if self._role_backup_path is None:
            return
        with self._backup_io_lock:
            self._sync_role_toggle_backup_io_locked(
                overwrite_guild_settings_id=overwrite_guild_settings_id,
                overwrite_user_key=overwrite_user_key,
                overwrite_purchase_prices_guild_id=overwrite_purchase_prices_guild_id,
            )

    def _sync_role_toggle_backup_io_locked(
        self,
        *,
        overwrite_guild_settings_id: int | None = None,
        overwrite_user_key: tuple[int, int] | None = None,
        overwrite_purchase_prices_guild_id: int | None = None,
    ) -> None:
        if self._role_backup_path is None:
            return
        backup = self._load_role_backup_raw()
        guilds_map: dict[str, dict] = backup.setdefault("guilds", {})

        for row in self._conn.execute(
            "SELECT guild_id, self_assignable_role_ids FROM guild_settings"
        ).fetchall():
            gid = int(row["guild_id"])
            gid_key = str(gid)
            entry = guilds_map.setdefault(gid_key, {})
            try:
                db_roles = sorted(
                    {int(r) for r in json.loads(row["self_assignable_role_ids"])}
                )
            except (ValueError, TypeError):
                db_roles = []
            if gid == overwrite_guild_settings_id or db_roles:
                entry["self_assignable_role_ids"] = db_roles
            else:
                entry.setdefault("self_assignable_role_ids", [])
            entry.setdefault("users", {})
            entry.setdefault("purchase_prices", {})
            entry.setdefault("purchased_users", {})

        if overwrite_purchase_prices_guild_id is not None:
            ow_entry = guilds_map.setdefault(
                str(overwrite_purchase_prices_guild_id),
                {
                    "self_assignable_role_ids": [],
                    "users": {},
                    "purchase_prices": {},
                    "purchased_users": {},
                },
            )
            ow_entry["purchase_prices"] = {}

        for row in self._conn.execute(
            "SELECT guild_id, role_id, price FROM self_role_purchase_prices"
        ).fetchall():
            gid_key = str(int(row["guild_id"]))
            rid_key = str(int(row["role_id"]))
            price = int(row["price"])
            entry = guilds_map.setdefault(
                gid_key,
                {
                    "self_assignable_role_ids": [],
                    "users": {},
                    "purchase_prices": {},
                    "purchased_users": {},
                },
            )
            prices_map = entry.setdefault("purchase_prices", {})
            if isinstance(prices_map, dict) and price > 0:
                prices_map[rid_key] = price

        if overwrite_user_key is not None:
            ow_gid, ow_uid = overwrite_user_key
            ow_entry = guilds_map.get(str(ow_gid))
            if isinstance(ow_entry, dict) and isinstance(ow_entry.get("users"), dict):
                ow_entry["users"].pop(str(ow_uid), None)

        for row in self._conn.execute(
            "SELECT guild_id, user_id, role_id FROM user_toggleable_roles"
        ).fetchall():
            gid_key = str(int(row["guild_id"]))
            uid_key = str(int(row["user_id"]))
            rid = int(row["role_id"])
            entry = guilds_map.setdefault(
                gid_key,
                {
                    "self_assignable_role_ids": [],
                    "users": {},
                    "purchase_prices": {},
                    "purchased_users": {},
                },
            )
            users_map = entry.setdefault("users", {})
            existing: set[int] = set()
            for x in users_map.get(uid_key, []):
                try:
                    existing.add(int(x))
                except (ValueError, TypeError):
                    continue
            existing.add(rid)
            users_map[uid_key] = sorted(existing)

        for row in self._conn.execute(
            "SELECT guild_id, user_id, role_id FROM user_purchased_roles"
        ).fetchall():
            gid_key = str(int(row["guild_id"]))
            uid_key = str(int(row["user_id"]))
            rid = int(row["role_id"])
            entry = guilds_map.setdefault(
                gid_key,
                {
                    "self_assignable_role_ids": [],
                    "users": {},
                    "purchase_prices": {},
                    "purchased_users": {},
                },
            )
            purchased_map = entry.setdefault("purchased_users", {})
            existing_p: set[int] = set()
            for x in purchased_map.get(uid_key, []):
                try:
                    existing_p.add(int(x))
                except (ValueError, TypeError):
                    continue
            existing_p.add(rid)
            purchased_map[uid_key] = sorted(existing_p)

        tmp_path = self._role_backup_path.with_name(f"{self._role_backup_path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            self._role_backup_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(
                json.dumps(backup, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, self._role_backup_path)
        except OSError as exc:
            logger.warning("非暗号化ロールバックアップの保存に失敗しました: %s", exc)
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    def _auto_restore_role_backup_if_empty(self) -> None:
        if self._role_backup_path is None or not self._role_backup_path.exists():
            return
        with self._lock:
            has_any_toggle = self._conn.execute(
                "SELECT 1 FROM user_toggleable_roles LIMIT 1"
            ).fetchone()
            has_any_purchased = self._conn.execute(
                "SELECT 1 FROM user_purchased_roles LIMIT 1"
            ).fetchone()
        if has_any_toggle is None and has_any_purchased is None:
            restored_guilds, restored_entries = self.restore_role_toggle_backup()
            if restored_guilds or restored_entries:
                logger.info(
                    "非暗号化バックアップからロール履歴を自動復元しました (guilds=%d, entries=%d)",
                    restored_guilds,
                    restored_entries,
                )

    def restore_role_toggle_backup(
        self,
        guild_id: int | None = None,
        *,
        excluded_role_ids: set[int] | None = None,
    ) -> tuple[int, int]:
        """非暗号化バックアップからロール付け外し設定・ユーザー履歴を復元する。

        特権ロール（管理・モデレーター・発信許可）および `excluded_role_ids` に含まれるロールは
        権限昇格防止のため復元対象から自動的に除外する。
        """
        if self._role_backup_path is None:
            return (0, 0)

        restored_guilds = 0
        restored_entries = 0
        extra_excluded = set(excluded_role_ids) if excluded_role_ids else set()

        with self._lock:
            if self._closed or not self._role_backup_path.exists():
                return (0, 0)
            with self._backup_io_lock:
                backup = self._load_role_backup_raw()
            guilds_map = backup.get("guilds", {})
            if not isinstance(guilds_map, dict) or not guilds_map:
                return (0, 0)
            try:
                with self._immediate_tx_locked():
                    for gid_key, gdata in guilds_map.items():
                        try:
                            gid = int(gid_key)
                        except (ValueError, TypeError):
                            continue
                        if guild_id is not None and gid != guild_id:
                            continue
                        if not isinstance(gdata, dict):
                            continue

                        cur_gs = self._get_guild_settings_locked(gid)
                        sub_plan_rows = self._conn.execute(
                            "SELECT role_id FROM sub_role_plans WHERE guild_id = ?",
                            (gid,),
                        ).fetchall()
                        sub_plan_ids = {int(r["role_id"]) for r in sub_plan_rows}
                        privileged_or_excluded = (
                            set(cur_gs.admin_role_ids)
                            | set(cur_gs.stage_mod_role_ids)
                            | set(cur_gs.proxy_role_ids)
                            | extra_excluded
                        )
                        blocked_rids = privileged_or_excluded | sub_plan_ids

                        raw_self_roles = gdata.get("self_assignable_role_ids", [])
                        if isinstance(raw_self_roles, list) and raw_self_roles:
                            current_roles = list(cur_gs.self_assignable_role_ids)
                            if not current_roles:
                                parsed_roles: set[int] = set()
                                for r in raw_self_roles:
                                    try:
                                        rid_int = int(r)
                                    except (ValueError, TypeError):
                                        continue
                                    if rid_int not in blocked_rids:
                                        parsed_roles.add(rid_int)
                                if parsed_roles:
                                    serialized = json.dumps(sorted(parsed_roles))
                                    self._conn.execute(
                                        """
                                        INSERT INTO guild_settings (guild_id, self_assignable_role_ids)
                                        VALUES (?, ?)
                                        ON CONFLICT(guild_id) DO UPDATE SET self_assignable_role_ids = excluded.self_assignable_role_ids
                                        """,
                                        (gid, serialized),
                                    )
                                    self._invalidate_guild_settings_locked(gid)
                                    restored_guilds += 1

                        users_map = gdata.get("users", {})
                        if isinstance(users_map, dict):
                            for uid_key, rids in users_map.items():
                                try:
                                    uid = int(uid_key)
                                except (ValueError, TypeError):
                                    continue
                                if not isinstance(rids, list):
                                    continue
                                for rid in rids:
                                    try:
                                        rid_int = int(rid)
                                    except (ValueError, TypeError):
                                        continue
                                    if rid_int in blocked_rids:
                                        continue
                                    cur = self._conn.execute(
                                        """
                                        INSERT OR IGNORE INTO user_toggleable_roles (guild_id, user_id, role_id)
                                        VALUES (?, ?, ?)
                                        """,
                                        (gid, uid, rid_int),
                                    )
                                    if cur.rowcount and cur.rowcount > 0:
                                        restored_entries += 1

                        raw_prices = gdata.get("purchase_prices", {})
                        if isinstance(raw_prices, dict) and raw_prices:
                            has_prices = self._conn.execute(
                                "SELECT 1 FROM self_role_purchase_prices WHERE guild_id = ? LIMIT 1",
                                (gid,),
                            ).fetchone()
                            if has_prices is None:
                                active_self_roles = set(
                                    self._get_guild_settings_locked(gid).self_assignable_role_ids
                                )
                                for rid_key, raw_price in raw_prices.items():
                                    try:
                                        rid_int = int(rid_key)
                                        price_int = int(raw_price)
                                    except (ValueError, TypeError):
                                        continue
                                    if (
                                        price_int <= 0
                                        or rid_int in blocked_rids
                                        or rid_int not in active_self_roles
                                    ):
                                        continue
                                    price_int = min(_SQLITE_INT64_MAX, price_int)
                                    self._conn.execute(
                                        """
                                        INSERT OR IGNORE INTO self_role_purchase_prices (guild_id, role_id, price)
                                        VALUES (?, ?, ?)
                                        """,
                                        (gid, rid_int, price_int),
                                    )

                        purchased_map = gdata.get("purchased_users", {})
                        if isinstance(purchased_map, dict):
                            now_str = _now_jst_str()
                            for uid_key, rids in purchased_map.items():
                                try:
                                    uid = int(uid_key)
                                except (ValueError, TypeError):
                                    continue
                                if not isinstance(rids, list):
                                    continue
                                for rid in rids:
                                    try:
                                        rid_int = int(rid)
                                    except (ValueError, TypeError):
                                        continue
                                    if rid_int in privileged_or_excluded:
                                        continue
                                    cur = self._conn.execute(
                                        """
                                        INSERT OR IGNORE INTO user_purchased_roles (guild_id, user_id, role_id, price_paid, purchased_at)
                                        VALUES (?, ?, ?, 0, ?)
                                        """,
                                        (gid, uid, rid_int, now_str),
                                    )
                                    if cur.rowcount and cur.rowcount > 0:
                                        restored_entries += 1
            finally:
                self._guild_settings_cache.clear()
        return (restored_guilds, restored_entries)

    def set_tadocoin_excluded_channels(
        self, guild_id: int, channel_ids: list[int]
    ) -> GuildSettings:
        serialized = json.dumps(sorted(set(int(c) for c in channel_ids)))
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, tadocoin_excluded_channel_ids)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET tadocoin_excluded_channel_ids = excluded.tadocoin_excluded_channel_ids
                    """,
                    (guild_id, serialized),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    # --- タドコイン & リーダーボード ---

    def get_tadocoin_balance(self, guild_id: int, user_id: int) -> int:
        with self._lock:
            if self._closed:
                return 0
            row = self._conn.execute(
                "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
        return int(row["balance"]) if row is not None else 0

    def add_tadocoin(self, guild_id: int, user_id: int, delta: int) -> int:
        with self._lock:
            if self._closed:
                return 0
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(row["balance"]) if row is not None else 0
                new_balance = max(0, min(_SQLITE_INT64_MAX, current + int(delta)))
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_balance),
                )
                return new_balance

    def set_tadocoin(self, guild_id: int, user_id: int, amount: int) -> int:
        new_balance = max(0, min(_SQLITE_INT64_MAX, int(amount)))
        with self._lock:
            if self._closed:
                return 0
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_balance),
                )
        return new_balance

    def try_spend_tadocoin(
        self, guild_id: int, user_id: int, amount: int
    ) -> tuple[bool, int]:
        cost = int(amount)
        if cost <= 0:
            with self._lock:
                if self._closed:
                    return False, 0
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                return False, int(row["balance"]) if row is not None else 0
        with self._lock:
            if self._closed:
                return False, 0
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(row["balance"]) if row is not None else 0
                if current < cost:
                    return False, current
                new_balance = current - cost
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_balance),
                )
                return True, new_balance

    # --- ゲーム賭け金エスクロー（異常終了時の返金保護） ---

    def upsert_game_escrow(
        self,
        escrow_id: str,
        guild_id: int,
        user_id: int,
        amount: int,
        game_type: str,
    ) -> None:
        val = min(_SQLITE_INT64_MAX, int(amount))
        now_str = _now_jst_str()
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                if val <= 0:
                    self._conn.execute(
                        "DELETE FROM game_escrows WHERE escrow_id = ?",
                        (escrow_id,),
                    )
                else:
                    self._conn.execute(
                        """
                        INSERT INTO game_escrows (escrow_id, guild_id, user_id, amount, game_type, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(escrow_id) DO UPDATE SET
                            amount = excluded.amount,
                            created_at = excluded.created_at
                        """,
                        (escrow_id, guild_id, user_id, val, game_type, now_str),
                    )

    def delete_game_escrow(self, escrow_id: str) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    "DELETE FROM game_escrows WHERE escrow_id = ?",
                    (escrow_id,),
                )

    def delete_game_escrows_by_prefix(self, prefix: str) -> None:
        if not prefix or not prefix.endswith(":"):
            raise ValueError("escrow prefix must not be empty and must end with ':'")
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    "DELETE FROM game_escrows WHERE escrow_id LIKE ? ESCAPE '\\'",
                    (f"{escaped}%",),
                )

    def _has_pending_role_purchase_escrow_locked(
        self, guild_id: int, user_id: int, role_id: int
    ) -> bool:
        exact_role = f"rolebuy:{guild_id}:{user_id}:{role_id}"
        prefix_role = f"{exact_role}:"
        exact_sub = f"subbuy:{guild_id}:{user_id}:{role_id}"
        prefix_sub = f"{exact_sub}:"
        row = self._conn.execute(
            """
            SELECT 1 FROM game_escrows
            WHERE guild_id = ? AND user_id = ?
              AND game_type IN ('role_purchase', 'sub_purchase')
              AND (
                  escrow_id = ? OR escrow_id LIKE ?
                  OR escrow_id = ? OR escrow_id LIKE ?
              )
            LIMIT 1
            """,
            (guild_id, user_id, exact_role, f"{prefix_role}%", exact_sub, f"{prefix_sub}%"),
        ).fetchone()
        return row is not None

    def has_pending_role_purchase_escrow(
        self, guild_id: int, user_id: int, role_id: int
    ) -> bool:
        """同一 (guild_id, user_id, role_id) の未精算ロール購入・サブスク加入エスクローが存在するか返す。"""
        with self._lock:
            if self._closed:
                return False
            return self._has_pending_role_purchase_escrow_locked(
                guild_id, user_id, role_id
            )

    def try_spend_and_upsert_escrow_status(
        self,
        guild_id: int,
        user_id: int,
        amount: int,
        escrow_id: str,
        game_type: str,
        *,
        reject_if_pending_role_id: int | None = None,
    ) -> tuple[str, int]:
        """残高減算とゲーム賭け金エスクロー登録を単一トランザクションで原子的に実行し詳細ステータスを返す。"""
        cost = int(amount)
        now_str = _now_jst_str()
        with self._lock:
            if self._closed:
                return "closed", 0
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(row["balance"]) if row is not None else 0
                if reject_if_pending_role_id is not None and self._has_pending_role_purchase_escrow_locked(
                    guild_id, user_id, int(reject_if_pending_role_id)
                ):
                    return "pending_escrow", current
                if cost <= 0:
                    return "invalid", current
                if current < cost:
                    return "insufficient", current
                existing_escrow = self._conn.execute(
                    "SELECT amount, guild_id, user_id FROM game_escrows WHERE escrow_id = ?",
                    (escrow_id,),
                ).fetchone()
                if existing_escrow is not None and (
                    int(existing_escrow["guild_id"]) != guild_id
                    or int(existing_escrow["user_id"]) != user_id
                ):
                    return "conflict", current
                prev_escrow_amount = int(existing_escrow["amount"]) if existing_escrow is not None else 0
                if prev_escrow_amount + cost > _SQLITE_INT64_MAX:
                    return "overflow", current
                new_balance = current - cost
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_balance),
                )
                self._conn.execute(
                    """
                    INSERT INTO game_escrows (escrow_id, guild_id, user_id, amount, game_type, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(escrow_id) DO UPDATE SET
                        amount = ?,
                        created_at = excluded.created_at
                    """,
                    (
                        escrow_id,
                        guild_id,
                        user_id,
                        cost,
                        game_type,
                        now_str,
                        prev_escrow_amount + cost,
                    ),
                )
                return "ok", new_balance

    def try_spend_and_upsert_escrow(
        self,
        guild_id: int,
        user_id: int,
        amount: int,
        escrow_id: str,
        game_type: str,
        *,
        reject_if_pending_role_id: int | None = None,
    ) -> tuple[bool, int]:
        """残高減算とゲーム賭け金エスクロー登録を単一トランザクションで原子的に実行する。"""
        status, bal = self.try_spend_and_upsert_escrow_status(
            guild_id,
            user_id,
            amount,
            escrow_id,
            game_type,
            reject_if_pending_role_id=reject_if_pending_role_id,
        )
        return status == "ok", bal

    def refund_single_game_escrow(
        self,
        escrow_id: str,
        guild_id: int,
        user_id: int,
        amount: int,
    ) -> int:
        """単一エスクローの削除とタドコイン返金を単一トランザクションで原子的に実行する。"""
        val = int(amount)
        with self._lock:
            if self._closed:
                return 0
            if val <= 0:
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                return int(row["balance"]) if row is not None else 0
            with self._immediate_tx_locked():
                escrow_row = self._conn.execute(
                    "SELECT amount FROM game_escrows WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                    (escrow_id, guild_id, user_id),
                ).fetchone()
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(row["balance"]) if row is not None else 0
                if escrow_row is None or val <= 0:
                    return current
                existing_amount = int(escrow_row["amount"])
                refund_val = min(val, max(0, existing_amount))
                remaining_amount = existing_amount - refund_val
                if remaining_amount > 0:
                    self._conn.execute(
                        "UPDATE game_escrows SET amount = ? WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                        (remaining_amount, escrow_id, guild_id, user_id),
                    )
                else:
                    self._conn.execute(
                        "DELETE FROM game_escrows WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                        (escrow_id, guild_id, user_id),
                    )
                if refund_val <= 0:
                    return current
                new_balance = max(0, min(_SQLITE_INT64_MAX, current + refund_val))
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_balance),
                )
                return new_balance

    def replace_game_escrows_by_prefix(
        self,
        prefix: str,
        entries: list[tuple[str, int, int, int, str]],
    ) -> None:
        """プレフィックス配下の全エスクローを単一トランザクションで原子的に置換する。"""
        if not prefix or not prefix.endswith(":"):
            raise ValueError("escrow prefix must not be empty and must end with ':'")
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        now_str = _now_jst_str()
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    "DELETE FROM game_escrows WHERE escrow_id LIKE ? ESCAPE '\\'",
                    (f"{escaped}%",),
                )
                for escrow_id, gid, uid, amt, gtype in entries:
                    val = min(_SQLITE_INT64_MAX, int(amt))
                    if val <= 0:
                        continue
                    self._conn.execute(
                        """
                        INSERT INTO game_escrows (escrow_id, guild_id, user_id, amount, game_type, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (escrow_id, gid, uid, val, gtype, now_str),
                    )

    def settle_game_escrows(
        self,
        prefix: str,
        payouts: list[tuple[int, int, int]],
    ) -> bool:
        """プレフィックス配下のエスクロー全削除と複数ユーザーへの配当付与を単一トランザクションで実行する。"""
        if not prefix or not prefix.endswith(":"):
            raise ValueError("escrow prefix must not be empty and must end with ':'")
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    "DELETE FROM game_escrows WHERE escrow_id LIKE ? ESCAPE '\\'",
                    (f"{escaped}%",),
                )
                if (cur.rowcount or 0) == 0:
                    return False
                for gid, uid, amt in payouts:
                    delta = int(amt)
                    if delta <= 0:
                        continue
                    row = self._conn.execute(
                        "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                        (gid, uid),
                    ).fetchone()
                    current = int(row["balance"]) if row is not None else 0
                    new_balance = max(0, min(_SQLITE_INT64_MAX, current + delta))
                    self._conn.execute(
                        """
                        INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                        """,
                        (gid, uid, new_balance),
                    )
            return True

    def try_play_slot_atomic_status(
        self,
        guild_id: int,
        user_id: int,
        bet: int,
        payout: int,
        cooldown_until_ts: float,
        *,
        now_ts: float | None = None,
    ) -> tuple[str, int]:
        """スロットの賭け金消費・配当加算・クールダウン記録を単一トランザクションで実行し、詳細ステータスを返す。

        Returns:
            (status, balance): status は "ok" / "cooldown" / "insufficient" / "closed"
        """
        cost = int(bet)
        win = max(0, min(_SQLITE_INT64_MAX, int(payout)))
        check_now = time.time() if now_ts is None else float(now_ts)
        if not math.isfinite(cooldown_until_ts) or not math.isfinite(check_now):
            raise ValueError("timestamp must be finite")
        if cost <= 0:
            with self._lock:
                if self._closed:
                    return "closed", 0
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                return "insufficient", int(row["balance"]) if row is not None else 0
        with self._lock:
            if self._closed:
                return "closed", 0
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(row["balance"]) if row is not None else 0
                cd_row = self._conn.execute(
                    """
                    SELECT until_ts FROM user_cooldowns
                    WHERE guild_id = ? AND user_id = ? AND action_key = 'slot'
                    """,
                    (guild_id, user_id),
                ).fetchone()
                if cd_row is not None and float(cd_row["until_ts"]) > check_now:
                    return "cooldown", current
                if current < cost:
                    return "insufficient", current
                new_balance = max(0, min(_SQLITE_INT64_MAX, current - cost + win))
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_balance),
                )
                self._conn.execute(
                    """
                    INSERT INTO user_cooldowns (guild_id, user_id, action_key, until_ts, last_reward)
                    VALUES (?, ?, 'slot', ?, ?)
                    ON CONFLICT(guild_id, user_id, action_key) DO UPDATE SET
                        until_ts = excluded.until_ts,
                        last_reward = excluded.last_reward
                    """,
                    (guild_id, user_id, float(cooldown_until_ts), win),
                )
                return "ok", new_balance

    def try_play_slot_atomic(
        self,
        guild_id: int,
        user_id: int,
        bet: int,
        payout: int,
        cooldown_until_ts: float,
        *,
        now_ts: float | None = None,
    ) -> tuple[bool, int]:
        """スロットの賭け金消費・配当加算・クールダウン記録を単一トランザクションで実行する。"""
        status, balance = self.try_play_slot_atomic_status(
            guild_id,
            user_id,
            bet,
            payout,
            cooldown_until_ts,
            now_ts=now_ts,
        )
        return (status == "ok"), balance

    def try_draw_omikuji_atomic(
        self,
        guild_id: int,
        user_id: int,
        draw_date: str,
        tier_name: str,
        reward: int,
    ) -> tuple[bool, int]:
        """当日未実行であればおみくじ記録と報酬加算を単一トランザクションで実行する。"""
        now_str = _now_jst_str()
        delta = int(reward)
        with self._lock:
            if self._closed:
                return False, 0
            with self._immediate_tx_locked():
                existing = self._conn.execute(
                    "SELECT drawn_date FROM omikuji_history WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                if existing is not None and str(existing["drawn_date"]) >= draw_date:
                    bal_row = self._conn.execute(
                        "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                        (guild_id, user_id),
                    ).fetchone()
                    return False, int(bal_row["balance"]) if bal_row is not None else 0
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO omikuji_history (guild_id, user_id, drawn_date, result_name, drawn_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (guild_id, user_id, draw_date, tier_name, now_str),
                )
                bal_row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(bal_row["balance"]) if bal_row is not None else 0
                new_balance = max(0, min(_SQLITE_INT64_MAX, current + delta))
                if delta != 0:
                    self._conn.execute(
                        """
                        INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                        """,
                        (guild_id, user_id, new_balance),
                    )
                return True, new_balance

    def try_enter_kenja_atomic_checked(
        self,
        guild_id: int,
        user_id: int,
        action_key: str,
        reward: int,
        cooldown_until_ts: float,
        *,
        now_ts: float | None = None,
    ) -> tuple[bool, int]:
        """賢者タイムの報酬加算とクールダウン永続化を単一トランザクションで実行し、(成功可否, 残高) を返す。"""
        delta = max(0, min(_SQLITE_INT64_MAX, int(reward)))
        check_now = time.time() if now_ts is None else float(now_ts)
        if not math.isfinite(cooldown_until_ts) or not math.isfinite(check_now):
            raise ValueError("timestamp must be finite")
        with self._lock:
            if self._closed:
                return False, 0
            with self._immediate_tx_locked():
                bal_row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(bal_row["balance"]) if bal_row is not None else 0
                cd_row = self._conn.execute(
                    """
                    SELECT until_ts FROM user_cooldowns
                    WHERE guild_id = ? AND user_id = ? AND action_key = ?
                    """,
                    (guild_id, user_id, action_key),
                ).fetchone()
                if cd_row is not None and float(cd_row["until_ts"]) > check_now:
                    return False, current
                new_balance = max(0, min(_SQLITE_INT64_MAX, current + delta))
                if delta > 0:
                    self._conn.execute(
                        """
                        INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                        """,
                        (guild_id, user_id, new_balance),
                    )
                self._conn.execute(
                    """
                    INSERT INTO user_cooldowns (guild_id, user_id, action_key, until_ts, last_reward)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, user_id, action_key) DO UPDATE SET
                        until_ts = excluded.until_ts,
                        last_reward = excluded.last_reward
                    """,
                    (guild_id, user_id, action_key, float(cooldown_until_ts), delta),
                )
                return True, new_balance

    def try_enter_kenja_atomic(
        self,
        guild_id: int,
        user_id: int,
        action_key: str,
        reward: int,
        cooldown_until_ts: float,
        *,
        now_ts: float | None = None,
    ) -> int:
        """賢者タイムの報酬加算とクールダウン永続化を単一トランザクションで実行する。"""
        _, balance = self.try_enter_kenja_atomic_checked(
            guild_id,
            user_id,
            action_key,
            reward,
            cooldown_until_ts,
            now_ts=now_ts,
        )
        return balance

    def refund_all_game_escrows(self) -> list[tuple[int, int, int, str]]:
        """未精算のゲーム賭け金エスクロー（ロール購入・サブスク加入を除く）をタドコイン残高へ原子的に返金する。"""
        refunded: list[tuple[int, int, int, str]] = []
        with self._lock:
            if self._closed:
                return refunded
            with self._immediate_tx_locked():
                rows = self._conn.execute(
                    """
                    SELECT guild_id, user_id, amount, game_type
                    FROM game_escrows
                    WHERE game_type NOT IN ('role_purchase', 'sub_purchase')
                    """
                ).fetchall()
                for row in rows:
                    gid = int(row["guild_id"])
                    uid = int(row["user_id"])
                    amt = int(row["amount"])
                    gtype = str(row["game_type"])
                    if amt <= 0:
                        continue
                    bal_row = self._conn.execute(
                        "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                        (gid, uid),
                    ).fetchone()
                    cur_bal = int(bal_row["balance"]) if bal_row is not None else 0
                    new_bal = max(0, min(_SQLITE_INT64_MAX, cur_bal + amt))
                    self._conn.execute(
                        """
                        INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                        """,
                        (gid, uid, new_bal),
                    )
                    refunded.append((gid, uid, amt, gtype))
                if rows:
                    self._conn.execute(
                        "DELETE FROM game_escrows WHERE game_type NOT IN ('role_purchase', 'sub_purchase')"
                    )
        return refunded

    def get_game_escrow(
        self,
        escrow_id: str,
    ) -> tuple[str, int, int, int, str] | None:
        """指定した escrow_id の未精算エスクロー (escrow_id, guild_id, user_id, amount, game_type) を返す。"""
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                """
                SELECT escrow_id, guild_id, user_id, amount, game_type
                FROM game_escrows
                WHERE escrow_id = ?
                """,
                (escrow_id,),
            ).fetchone()
        if row is None:
            return None
        return (
            str(row["escrow_id"]),
            int(row["guild_id"]),
            int(row["user_id"]),
            int(row["amount"]),
            str(row["game_type"]),
        )

    def get_pending_role_purchase_escrows(
        self,
        *,
        min_age_seconds: int = 0,
    ) -> list[tuple[str, int, int, int, str]]:
        """未精算のロール購入・サブスク加入エスクロー一覧 (escrow_id, guild_id, user_id, amount, game_type) を返す。

        min_age_seconds > 0 が指定された場合、作成から指定秒数以上経過したレコードのみ返す。
        """
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT escrow_id, guild_id, user_id, amount, game_type, created_at
                FROM game_escrows
                WHERE game_type IN ('role_purchase', 'sub_purchase')
                """
            ).fetchall()
        min_age = max(0, int(min_age_seconds))
        cutoff_ts = time.time() - min_age if min_age > 0 else None
        result: list[tuple[str, int, int, int, str]] = []
        for r in rows:
            if cutoff_ts is not None:
                created_ts = _parse_jst_str_to_ts(str(r["created_at"]))
                if created_ts is not None and created_ts > cutoff_ts:
                    continue
            result.append(
                (
                    str(r["escrow_id"]),
                    int(r["guild_id"]),
                    int(r["user_id"]),
                    int(r["amount"]),
                    str(r["game_type"]),
                )
            )
        return result

    # --- 永続クールダウン（再起動時の連打リセット防止） ---

    def get_user_cooldown(
        self, guild_id: int, user_id: int, action_key: str
    ) -> tuple[float, int] | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                """
                SELECT until_ts, last_reward
                FROM user_cooldowns
                WHERE guild_id = ? AND user_id = ? AND action_key = ?
                """,
                (guild_id, user_id, action_key),
            ).fetchone()
        if row is None:
            return None
        return (float(row["until_ts"]), int(row["last_reward"]))

    def try_grant_cooldown_reward_atomic(
        self,
        guild_id: int,
        user_id: int,
        action_key: str,
        reward: int,
        cooldown_until_ts: float,
        *,
        now_ts: float | None = None,
    ) -> tuple[bool, int]:
        """クールダウン確認・残高加算・クールダウン記録を単一トランザクションで原子的に実行する。"""
        val = max(0, min(_SQLITE_INT64_MAX, int(reward)))
        current_now = time.time() if now_ts is None else float(now_ts)
        until_val = float(cooldown_until_ts)
        if not math.isfinite(current_now) or not math.isfinite(until_val):
            return False, 1
        with self._lock:
            if self._closed:
                return False, 0
            with self._immediate_tx_locked():
                cd_row = self._conn.execute(
                    "SELECT until_ts FROM user_cooldowns WHERE guild_id = ? AND user_id = ? AND action_key = ?",
                    (guild_id, user_id, action_key),
                ).fetchone()
                if cd_row is not None and float(cd_row["until_ts"]) > current_now:
                    return False, max(1, int(float(cd_row["until_ts"]) - current_now))
                bal_row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                cur_bal = int(bal_row["balance"]) if bal_row is not None else 0
                new_bal = max(0, min(_SQLITE_INT64_MAX, cur_bal + val))
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_bal),
                )
                self._conn.execute(
                    """
                    INSERT INTO user_cooldowns (guild_id, user_id, action_key, until_ts, last_reward)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, user_id, action_key) DO UPDATE SET
                        until_ts = excluded.until_ts,
                        last_reward = excluded.last_reward
                    """,
                    (guild_id, user_id, action_key, float(cooldown_until_ts), max(0, min(_SQLITE_INT64_MAX, val))),
                )
                return True, new_bal

    def set_user_cooldown(
        self,
        guild_id: int,
        user_id: int,
        action_key: str,
        until_ts: float,
        last_reward: int = 0,
    ) -> None:
        until_val = float(until_ts)
        if not math.isfinite(until_val):
            raise ValueError("until_ts must be finite")
        reward_val = max(0, min(_SQLITE_INT64_MAX, int(last_reward)))
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO user_cooldowns (guild_id, user_id, action_key, until_ts, last_reward)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, user_id, action_key) DO UPDATE SET
                        until_ts = excluded.until_ts,
                        last_reward = excluded.last_reward
                    """,
                    (guild_id, user_id, action_key, until_val, reward_val),
                )

    def delete_user_cooldown(
        self, guild_id: int, user_id: int, action_key: str
    ) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    "DELETE FROM user_cooldowns WHERE guild_id = ? AND user_id = ? AND action_key = ?",
                    (guild_id, user_id, action_key),
                )

    def get_tadocoin_leaderboard(
        self, guild_id: int, *, limit: int = 10
    ) -> list[tuple[int, int]]:
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT user_id, balance
                FROM tadocoin_balances
                WHERE guild_id = ? AND balance > 0
                ORDER BY balance DESC, user_id ASC
                LIMIT ?
                """,
                (guild_id, max(1, min(1000, int(limit)))),
            ).fetchall()
        return [(int(r["user_id"]), int(r["balance"])) for r in rows]

    def get_tadocoin_user_rank(
        self, guild_id: int, user_id: int
    ) -> tuple[int, int] | None:
        """指定ユーザーのタドコイン所持量順位 (1始まり) と所持量を返す。"""
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                """
                SELECT balance
                FROM tadocoin_balances
                WHERE guild_id = ? AND user_id = ? AND balance > 0
                """,
                (guild_id, user_id),
            ).fetchone()
            if row is None:
                return None
            balance = int(row["balance"])
            rank_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM tadocoin_balances
                WHERE guild_id = ? AND balance > 0
                  AND (balance > ? OR (balance = ? AND user_id < ?))
                """,
                (guild_id, balance, balance, user_id),
            ).fetchone()
            rank = (int(rank_row["cnt"]) if rank_row is not None else 0) + 1
            return rank, balance

    def set_binjou_channels_inverted(
        self, guild_id: int, inverted: bool
    ) -> GuildSettings:
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, binjou_channels_inverted)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        binjou_channels_inverted = excluded.binjou_channels_inverted
                    """,
                    (guild_id, 1 if inverted else 0),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_tadocoin_excluded_channels_inverted(
        self, guild_id: int, inverted: bool
    ) -> GuildSettings:
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, tadocoin_excluded_channels_inverted)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        tadocoin_excluded_channels_inverted = excluded.tadocoin_excluded_channels_inverted
                    """,
                    (guild_id, 1 if inverted else 0),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_fun_command_channels(
        self, guild_id: int, channel_ids: list[int]
    ) -> GuildSettings:
        serialized = json.dumps(sorted(set(int(c) for c in channel_ids)))
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, fun_command_channel_ids)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        fun_command_channel_ids = excluded.fun_command_channel_ids
                    """,
                    (guild_id, serialized),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def set_fun_command_channels_inverted(
        self, guild_id: int, inverted: bool
    ) -> GuildSettings:
        with self._lock:
            if self._closed:
                return GuildSettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, fun_command_channels_inverted)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        fun_command_channels_inverted = excluded.fun_command_channels_inverted
                    """,
                    (guild_id, 1 if inverted else 0),
                )
            self._invalidate_guild_settings_locked(guild_id)
            return self._get_guild_settings_locked(guild_id)

    def has_cleared_shinkei(
        self, guild_id: int, difficulty: str, user_id: int
    ) -> bool:
        """指定ユーザーが指定難易度の神経衰弱をクリア済みかどうかを返す。"""
        with self._lock:
            if self._closed:
                return False
            row = self._conn.execute(
                """
                SELECT 1 FROM shinkei_records
                WHERE guild_id = ? AND difficulty = ? AND user_id = ?
                LIMIT 1
                """,
                (guild_id, difficulty, user_id),
            ).fetchone()
            return row is not None

    def record_shinkei_clear(
        self,
        guild_id: int,
        difficulty: str,
        user_id: int,
        elapsed_sec: float,
        moves: int,
    ) -> bool:
        """神経衰弱のクリアタイムを記録し、自己ベスト更新なら True を返す。"""
        sec_val = float(elapsed_sec)
        if not math.isfinite(sec_val) or sec_val < 0.0:
            raise ValueError("elapsed_sec must be finite and non-negative")
        now_str = _now_jst_str()
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    """
                    SELECT best_time_sec FROM shinkei_records
                    WHERE guild_id = ? AND difficulty = ? AND user_id = ?
                    """,
                    (guild_id, difficulty, user_id),
                ).fetchone()
                if row is not None and float(row["best_time_sec"]) <= elapsed_sec:
                    return False
                self._conn.execute(
                    """
                    INSERT INTO shinkei_records (guild_id, difficulty, user_id, best_time_sec, moves, achieved_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, difficulty, user_id) DO UPDATE SET
                        best_time_sec = excluded.best_time_sec,
                        moves = excluded.moves,
                        achieved_at = excluded.achieved_at
                    """,
                    (guild_id, difficulty, user_id, float(elapsed_sec), int(moves), now_str),
                )
        return True

    def get_shinkei_leaderboard(
        self, guild_id: int, difficulty: str, *, limit: int = 10
    ) -> list[tuple[int, float, int]]:
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT user_id, best_time_sec, moves
                FROM shinkei_records
                WHERE guild_id = ? AND difficulty = ?
                ORDER BY best_time_sec ASC, moves ASC
                LIMIT ?
                """,
                (guild_id, difficulty, max(1, min(1000, int(limit)))),
            ).fetchall()
        return [
            (int(r["user_id"]), float(r["best_time_sec"]), int(r["moves"]))
            for r in rows
        ]

    def get_shinkei_user_rank(
        self, guild_id: int, difficulty: str, user_id: int
    ) -> tuple[int, float, int] | None:
        """指定ユーザーの神経衰弱クリア順位 (1始まり) と記録を返す。"""
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                """
                SELECT best_time_sec, moves
                FROM shinkei_records
                WHERE guild_id = ? AND difficulty = ? AND user_id = ?
                """,
                (guild_id, difficulty, user_id),
            ).fetchone()
            if row is None:
                return None
            best_time = float(row["best_time_sec"])
            moves = int(row["moves"])
            rank_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM shinkei_records
                WHERE guild_id = ? AND difficulty = ?
                  AND (best_time_sec < ? OR (best_time_sec = ? AND moves < ?))
                """,
                (guild_id, difficulty, best_time, best_time, moves),
            ).fetchone()
            rank = (int(rank_row["cnt"]) if rank_row is not None else 0) + 1
            return rank, best_time, moves

    # --- サブスクロール（週次課金） ---

    def set_sub_role_plan(
        self, guild_id: int, role_id: int, weekly_cost: int
    ) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                if weekly_cost <= 0:
                    self._conn.execute(
                        "DELETE FROM sub_role_plans WHERE guild_id = ? AND role_id = ?",
                        (guild_id, role_id),
                    )
                else:
                    clamped_cost = min(_SQLITE_INT64_MAX, int(weekly_cost))
                    self._conn.execute(
                        """
                        INSERT INTO sub_role_plans (guild_id, role_id, weekly_cost)
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, role_id) DO UPDATE SET weekly_cost = excluded.weekly_cost
                        """,
                        (guild_id, role_id, clamped_cost),
                    )

    def get_sub_role_plans(self, guild_id: int) -> dict[int, int]:
        with self._lock:
            if self._closed:
                return {}
            rows = self._conn.execute(
                "SELECT role_id, weekly_cost FROM sub_role_plans WHERE guild_id = ? ORDER BY weekly_cost ASC, role_id ASC",
                (guild_id,),
            ).fetchall()
        return {int(r["role_id"]): int(r["weekly_cost"]) for r in rows}

    def subscribe_user_role(
        self, guild_id: int, user_id: int, role_id: int, next_billing_ts: int
    ) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO user_role_subscriptions (guild_id, user_id, role_id, next_billing_ts)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id, user_id, role_id) DO UPDATE SET next_billing_ts = excluded.next_billing_ts
                    """,
                    (guild_id, user_id, role_id, int(next_billing_ts)),
                )

    def complete_sub_role_purchase(
        self,
        guild_id: int,
        user_id: int,
        role_id: int,
        next_billing_ts: int,
        *,
        escrow_id: str | None = None,
        refund_amount: int = 0,
        price_paid: int = 0,
    ) -> bool:
        """サブスクロール購入の確定（契約登録・エスクロー削除、または返金＋エスクロー削除）を単一トランザクションで原子的に実行する。"""
        refund_val = int(refund_amount)
        paid_val = int(price_paid)
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                escrow_row = None
                if escrow_id:
                    escrow_row = self._conn.execute(
                        "SELECT amount FROM game_escrows WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                        (escrow_id, guild_id, user_id),
                    ).fetchone()
                    if escrow_row is None:
                        return False
                self._conn.execute(
                    """
                    INSERT INTO user_role_subscriptions (guild_id, user_id, role_id, next_billing_ts)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id, user_id, role_id) DO UPDATE SET next_billing_ts = excluded.next_billing_ts
                    """,
                    (guild_id, user_id, int(role_id), int(next_billing_ts)),
                )
                if escrow_id:
                    if refund_val > 0:
                        if escrow_row is not None:
                            existing_amount = int(escrow_row["amount"])
                            actual_refund = min(refund_val, max(0, existing_amount))
                            if actual_refund > 0 and existing_amount > actual_refund:
                                self._conn.execute(
                                    "UPDATE game_escrows SET amount = amount - ? WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                                    (actual_refund, escrow_id, guild_id, user_id),
                                )
                            else:
                                self._conn.execute(
                                    "DELETE FROM game_escrows WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                                    (escrow_id, guild_id, user_id),
                                )
                            if actual_refund > 0:
                                bal_row = self._conn.execute(
                                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                                    (guild_id, user_id),
                                ).fetchone()
                                current = int(bal_row["balance"]) if bal_row is not None else 0
                                new_balance = max(0, min(_SQLITE_INT64_MAX, current + actual_refund))
                                self._conn.execute(
                                    """
                                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                                    VALUES (?, ?, ?)
                                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                                    """,
                                    (guild_id, user_id, new_balance),
                                )
                    elif escrow_row is not None:
                        existing_amount = int(escrow_row["amount"])
                        if paid_val > 0 and existing_amount > paid_val:
                            self._conn.execute(
                                "UPDATE game_escrows SET amount = amount - ? WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                                (paid_val, escrow_id, guild_id, user_id),
                            )
                        else:
                            self._conn.execute(
                                "DELETE FROM game_escrows WHERE escrow_id = ? AND guild_id = ? AND user_id = ?",
                                (escrow_id, guild_id, user_id),
                            )
                elif refund_val > 0:
                    bal_row = self._conn.execute(
                        "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                        (guild_id, user_id),
                    ).fetchone()
                    current = int(bal_row["balance"]) if bal_row is not None else 0
                    new_balance = max(0, min(_SQLITE_INT64_MAX, current + refund_val))
                    self._conn.execute(
                        """
                        INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                        VALUES (?, ?, ?)
                        ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                        """,
                        (guild_id, user_id, new_balance),
                    )
            return True

    def unsubscribe_user_role(
        self, guild_id: int, user_id: int, role_id: int
    ) -> bool:
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                self._conn.execute(
                    "DELETE FROM user_role_subscriptions WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                    (guild_id, user_id, role_id),
                )
            return True

    def get_user_subscriptions(self, guild_id: int, user_id: int) -> dict[int, int]:
        with self._lock:
            if self._closed:
                return {}
            rows = self._conn.execute(
                "SELECT role_id, next_billing_ts FROM user_role_subscriptions WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchall()
        return {int(r["role_id"]): int(r["next_billing_ts"]) for r in rows}

    def get_due_subscriptions(
        self, now_ts: int, *, guild_id: int | None = None
    ) -> list[tuple[int, int, int, int]]:
        with self._lock:
            if self._closed:
                return []
            if guild_id is None:
                rows = self._conn.execute(
                    "SELECT guild_id, user_id, role_id, next_billing_ts FROM user_role_subscriptions WHERE next_billing_ts <= ?",
                    (int(now_ts),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT guild_id, user_id, role_id, next_billing_ts FROM user_role_subscriptions WHERE guild_id = ? AND next_billing_ts <= ?",
                    (guild_id, int(now_ts)),
                ).fetchall()
        return [
            (
                int(r["guild_id"]),
                int(r["user_id"]),
                int(r["role_id"]),
                int(r["next_billing_ts"]),
            )
            for r in rows
        ]

    def get_orphaned_subscriptions(
        self, *, guild_id: int | None = None
    ) -> list[tuple[int, int, int, int]]:
        """sub_role_plans から削除済みなのに残存している孤立サブスク契約を返す。"""
        with self._lock:
            if self._closed:
                return []
            if guild_id is None:
                rows = self._conn.execute(
                    """
                    SELECT s.guild_id, s.user_id, s.role_id, s.next_billing_ts
                    FROM user_role_subscriptions AS s
                    LEFT JOIN sub_role_plans AS p
                        ON s.guild_id = p.guild_id AND s.role_id = p.role_id
                    WHERE p.role_id IS NULL
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT s.guild_id, s.user_id, s.role_id, s.next_billing_ts
                    FROM user_role_subscriptions AS s
                    LEFT JOIN sub_role_plans AS p
                        ON s.guild_id = p.guild_id AND s.role_id = p.role_id
                    WHERE s.guild_id = ? AND p.role_id IS NULL
                    """,
                    (guild_id,),
                ).fetchall()
        return [
            (
                int(r["guild_id"]),
                int(r["user_id"]),
                int(r["role_id"]),
                int(r["next_billing_ts"]),
            )
            for r in rows
        ]

    def get_all_subscriptions(
        self, *, guild_id: int | None = None
    ) -> list[tuple[int, int, int, int]]:
        with self._lock:
            if self._closed:
                return []
            if guild_id is None:
                rows = self._conn.execute(
                    "SELECT guild_id, user_id, role_id, next_billing_ts FROM user_role_subscriptions"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT guild_id, user_id, role_id, next_billing_ts FROM user_role_subscriptions WHERE guild_id = ?",
                    (guild_id,),
                ).fetchall()
        return [
            (
                int(r["guild_id"]),
                int(r["user_id"]),
                int(r["role_id"]),
                int(r["next_billing_ts"]),
            )
            for r in rows
        ]

    def update_subscription_next_billing(
        self, guild_id: int, user_id: int, role_id: int, next_billing_ts: int
    ) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    UPDATE user_role_subscriptions
                    SET next_billing_ts = ?
                    WHERE guild_id = ? AND user_id = ? AND role_id = ?
                    """,
                    (int(next_billing_ts), guild_id, user_id, role_id),
                )

    def try_renew_subscription_billing_status(
        self,
        guild_id: int,
        user_id: int,
        role_id: int,
        cost: int,
        next_billing_ts: int,
        *,
        expected_next_billing_ts: int | None = None,
        verify_plan: bool = False,
    ) -> tuple[str, int]:
        """残高減算と次回引き落とし日時更新を原子的に実行し、詳細ステータスを返す。

        Returns:
            (status, balance): status は "ok" / "insufficient" / "conflict" / "invalid" / "closed"
        """
        spend = int(cost)
        if spend <= 0:
            with self._lock:
                if self._closed:
                    return "closed", 0
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                return "invalid", int(row["balance"]) if row is not None else 0
        with self._lock:
            if self._closed:
                return "closed", 0
            with self._immediate_tx_locked():
                sub_row = self._conn.execute(
                    """
                    SELECT next_billing_ts FROM user_role_subscriptions
                    WHERE guild_id = ? AND user_id = ? AND role_id = ?
                    """,
                    (guild_id, user_id, role_id),
                ).fetchone()
                row = self._conn.execute(
                    "SELECT balance FROM tadocoin_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                current = int(row["balance"]) if row is not None else 0
                if sub_row is None or (
                    expected_next_billing_ts is not None
                    and int(sub_row["next_billing_ts"]) != int(expected_next_billing_ts)
                ):
                    return "conflict", current
                if verify_plan:
                    plan_row = self._conn.execute(
                        "SELECT weekly_cost FROM sub_role_plans WHERE guild_id = ? AND role_id = ?",
                        (guild_id, role_id),
                    ).fetchone()
                    if plan_row is None or int(plan_row["weekly_cost"]) != spend:
                        return "conflict", current
                if current < spend:
                    return "insufficient", current
                new_balance = current - spend
                if expected_next_billing_ts is not None:
                    cur = self._conn.execute(
                        """
                        UPDATE user_role_subscriptions
                        SET next_billing_ts = ?
                        WHERE guild_id = ? AND user_id = ? AND role_id = ? AND next_billing_ts = ?
                        """,
                        (
                            int(next_billing_ts),
                            guild_id,
                            user_id,
                            role_id,
                            int(expected_next_billing_ts),
                        ),
                    )
                else:
                    cur = self._conn.execute(
                        """
                        UPDATE user_role_subscriptions
                        SET next_billing_ts = ?
                        WHERE guild_id = ? AND user_id = ? AND role_id = ?
                        """,
                        (int(next_billing_ts), guild_id, user_id, role_id),
                    )
                if (cur.rowcount or 0) == 0:
                    return "conflict", current
                self._conn.execute(
                    """
                    INSERT INTO tadocoin_balances (guild_id, user_id, balance)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, user_id) DO UPDATE SET balance = excluded.balance
                    """,
                    (guild_id, user_id, new_balance),
                )
                return "ok", new_balance

    def try_renew_subscription_billing(
        self,
        guild_id: int,
        user_id: int,
        role_id: int,
        cost: int,
        next_billing_ts: int,
        *,
        expected_next_billing_ts: int | None = None,
    ) -> tuple[bool, int]:
        """タドコイン残高の減算と次回引き落とし日時の更新を単一トランザクションで実行する。"""
        status, balance = self.try_renew_subscription_billing_status(
            guild_id,
            user_id,
            role_id,
            cost,
            next_billing_ts,
            expected_next_billing_ts=expected_next_billing_ts,
        )
        return (status == "ok"), balance

    def is_sub_notify_muted(
        self, guild_id: int, user_id: int, *, role_id: int | None = None
    ) -> bool:
        with self._lock:
            if self._closed:
                return False
            if role_id is None:
                row = self._conn.execute(
                    "SELECT 1 FROM user_role_subscriptions WHERE guild_id = ? AND user_id = ? AND notify_muted = 1 LIMIT 1",
                    (guild_id, user_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT 1 FROM user_role_subscriptions WHERE guild_id = ? AND user_id = ? AND role_id = ? AND notify_muted = 1 LIMIT 1",
                    (guild_id, user_id, role_id),
                ).fetchone()
        return row is not None

    def set_sub_notify_muted(
        self,
        guild_id: int,
        user_id: int,
        muted: bool,
        *,
        role_id: int | None = None,
    ) -> None:
        val = 1 if muted else 0
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                if role_id is None:
                    self._conn.execute(
                        "UPDATE user_role_subscriptions SET notify_muted = ? WHERE guild_id = ? AND user_id = ?",
                        (val, guild_id, user_id),
                    )
                else:
                    self._conn.execute(
                        "UPDATE user_role_subscriptions SET notify_muted = ? WHERE guild_id = ? AND user_id = ? AND role_id = ?",
                        (val, guild_id, user_id, role_id),
                    )

    def unmute_user_sub_notifications(self, user_id: int) -> int:
        with self._lock:
            if self._closed:
                return 0
            has_muted = self._conn.execute(
                "SELECT 1 FROM user_role_subscriptions WHERE user_id = ? AND notify_muted = 1 LIMIT 1",
                (user_id,),
            ).fetchone()
            if has_muted is None:
                return 0
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    "UPDATE user_role_subscriptions SET notify_muted = 0 WHERE user_id = ? AND notify_muted = 1",
                    (user_id,),
                )
                return cur.rowcount or 0

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT value FROM bot_meta WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO bot_meta (key, value)
                    VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )

    def reset_all_data(self) -> None:
        """DB 内の全テーブルおよび非暗号化ロールバックアップを完全に初期化する。"""
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                tables = [
                    r["name"]
                    for r in self._conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                ]
                for table_name in tables:
                    self._conn.execute(f'DELETE FROM "{table_name}";')
            self._guild_settings_cache.clear()
            self._bump_settings_cache.clear()
            if self._role_backup_path is not None:
                with self._backup_io_lock:
                    if self._role_backup_path.exists():
                        try:
                            self._role_backup_path.unlink()
                        except OSError:
                            pass
                    backup_dir = self._role_backup_path.parent / "role_toggle_backups"
                    if backup_dir.is_dir():
                        for snap in backup_dir.glob("role_toggle_backup_*.json"):
                            try:
                                snap.unlink()
                            except OSError:
                                pass

    # --- プロキシメッセージ履歴＆暗号化ログ ---

    def record_proxy_message(
        self,
        *,
        proxy_msg_id: int,
        guild_id: int,
        channel_id: int,
        author_id: int,
        content: str,
        reply_target_id: int | None = None,
    ) -> None:
        encrypted = self._cipher.encrypt(content)
        now = _now_jst_str()
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO proxy_messages (
                        proxy_msg_id, guild_id, channel_id, author_id,
                        reply_target_id, content_enc, created_at, edited_at,
                        is_deleted, deleted_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL)
                    """,
                    (
                        proxy_msg_id,
                        guild_id,
                        channel_id,
                        author_id,
                        reply_target_id,
                        encrypted,
                        now,
                    ),
                )
                self._enforce_record_limit_locked()

    def _enforce_record_limit_locked(self, *, force: bool = False) -> None:
        if self._max_records <= 0:
            return
        if not force:
            self._write_ops_since_trim += 1
            # 大容量本番設定時は 500 回書き込みごとにまとめて間引き、毎回のトリムを回避する
            if self._max_records > 1000 and self._write_ops_since_trim < 500:
                return
        self._write_ops_since_trim = 0

        cutoff_row = self._conn.execute(
            "SELECT proxy_msg_id FROM proxy_messages ORDER BY proxy_msg_id DESC LIMIT 1 OFFSET ?",
            (self._max_records - 1,),
        ).fetchone()
        if cutoff_row is not None:
            cutoff_msg_id = int(cutoff_row["proxy_msg_id"])
            self._conn.execute(
                "DELETE FROM proxy_messages WHERE proxy_msg_id < ?",
                (cutoff_msg_id,),
            )
            self._conn.execute(
                "DELETE FROM proxy_edit_history WHERE proxy_msg_id < ?",
                (cutoff_msg_id,),
            )

        # 孤立した編集履歴の一括掃除は起動時（force=True）のみ実行し、通常書き込み時の全表スキャンを避ける
        if force:
            self._conn.execute(
                """
                DELETE FROM proxy_edit_history
                WHERE proxy_msg_id NOT IN (SELECT proxy_msg_id FROM proxy_messages)
                """
            )

        hist_cutoff = self._conn.execute(
            "SELECT id FROM proxy_edit_history ORDER BY id DESC LIMIT 1 OFFSET ?",
            (self._max_records - 1,),
        ).fetchone()
        if hist_cutoff is not None:
            cutoff_hist_id = int(hist_cutoff["id"])
            self._conn.execute(
                "DELETE FROM proxy_edit_history WHERE id < ?",
                (cutoff_hist_id,),
            )

    def update_proxy_message_content(
        self, proxy_msg_id: int, new_content: str
    ) -> tuple[str | None, str]:
        """プロキシメッセージの本文を更新し、編集履歴（編集前・後・日時）を記録する。

        戻り値: (編集前本文 または None, 編集日時 JST)
        """
        new_encrypted = self._cipher.encrypt(new_content)
        now = _now_jst_str()
        old_encrypted: bytes | None = None
        with self._lock:
            if self._closed:
                return (None, now)
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    "SELECT guild_id, content_enc FROM proxy_messages WHERE proxy_msg_id = ?",
                    (proxy_msg_id,),
                ).fetchone()
                if row is not None:
                    old_encrypted = bytes(row["content_enc"])
                    self._conn.execute(
                        """
                        INSERT INTO proxy_edit_history (
                            proxy_msg_id, guild_id, old_content_enc, new_content_enc, edited_at
                        )
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            proxy_msg_id,
                            int(row["guild_id"]),
                            old_encrypted,
                            new_encrypted,
                            now,
                        ),
                    )
                    self._conn.execute(
                        """
                        UPDATE proxy_messages
                        SET content_enc = ?, edited_at = ?
                        WHERE proxy_msg_id = ?
                        """,
                        (new_encrypted, now, proxy_msg_id),
                    )
                    self._enforce_record_limit_locked()
        old_content = (
            self._cipher.decrypt(old_encrypted) if old_encrypted is not None else None
        )
        return old_content, now

    def get_edit_history(
        self, proxy_msg_id: int, *, limit: int = 10
    ) -> list[ProxyEditRecord]:
        """指定メッセージの編集履歴を新しい順で返す。"""
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT proxy_msg_id, old_content_enc, new_content_enc, edited_at
                FROM proxy_edit_history
                WHERE proxy_msg_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (proxy_msg_id, max(1, min(1000, int(limit)))),
            ).fetchall()
        return [
            ProxyEditRecord(
                proxy_msg_id=int(r["proxy_msg_id"]),
                old_content=self._cipher.decrypt(bytes(r["old_content_enc"])),
                new_content=self._cipher.decrypt(bytes(r["new_content_enc"])),
                edited_at=str(r["edited_at"]),
            )
            for r in rows
        ]

    def mark_proxy_message_deleted(self, proxy_msg_id: int) -> bool:
        now = _now_jst_str()
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    """
                    UPDATE proxy_messages
                    SET is_deleted = 1, deleted_at = COALESCE(deleted_at, ?)
                    WHERE proxy_msg_id = ? AND is_deleted = 0
                    """,
                    (now, proxy_msg_id),
                )
                return cur.rowcount > 0

    def get_proxy_author_id(self, proxy_msg_id: int) -> int | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT author_id FROM proxy_messages WHERE proxy_msg_id = ?",
                (proxy_msg_id,),
            ).fetchone()
        return int(row["author_id"]) if row is not None else None

    def get_proxy_message(self, proxy_msg_id: int) -> ProxyMessageRecord | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT * FROM proxy_messages WHERE proxy_msg_id = ?",
                (proxy_msg_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def get_replies_to_target(self, reply_target_id: int) -> list[tuple[int, int]]:
        """指定した返信先メッセージ ID を参照している未削除プロキシメッセージの (channel_id, proxy_msg_id) を返す。"""
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT channel_id, proxy_msg_id
                FROM proxy_messages
                WHERE reply_target_id = ? AND is_deleted = 0
                """,
                (reply_target_id,),
            ).fetchall()
        return [(int(r["channel_id"]), int(r["proxy_msg_id"])) for r in rows]

    def get_deleted_logs(
        self, guild_id: int, *, limit: int = 10, offset: int = 0
    ) -> list[ProxyMessageRecord]:
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT * FROM proxy_messages
                WHERE guild_id = ? AND is_deleted = 1
                ORDER BY deleted_at DESC, proxy_msg_id DESC
                LIMIT ? OFFSET ?
                """,
                (guild_id, max(1, min(1000, int(limit))), max(0, int(offset))),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def count_deleted_logs(self, guild_id: int) -> int:
        with self._lock:
            if self._closed:
                return 0
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM proxy_messages WHERE guild_id = ? AND is_deleted = 1",
                (guild_id,),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def _row_to_record(self, row: sqlite3.Row) -> ProxyMessageRecord:
        return ProxyMessageRecord(
            proxy_msg_id=int(row["proxy_msg_id"]),
            guild_id=int(row["guild_id"]),
            channel_id=int(row["channel_id"]),
            author_id=int(row["author_id"]),
            reply_target_id=(
                int(row["reply_target_id"]) if row["reply_target_id"] is not None else None
            ),
            content=self._cipher.decrypt(bytes(row["content_enc"])),
            created_at=str(row["created_at"]),
            edited_at=str(row["edited_at"]) if row["edited_at"] is not None else None,
            is_deleted=bool(row["is_deleted"]),
            deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
        )

    # --- おみくじ履歴 ---

    def get_omikuji_today(
        self, guild_id: int, user_id: int, today_jst: str
    ) -> tuple[str, str] | None:
        """本日（JST）すでにおみくじを引いていれば (結果名, 引いた日時) を返す。"""
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                """
                SELECT drawn_date, result_name, drawn_at
                FROM omikuji_history
                WHERE guild_id = ? AND user_id = ?
                """,
                (guild_id, user_id),
            ).fetchone()
        if row is not None and str(row["drawn_date"]) == today_jst:
            return str(row["result_name"]), str(row["drawn_at"])
        return None

    def record_omikuji_draw(
        self, guild_id: int, user_id: int, today_jst: str, result_name: str
    ) -> str:
        """おみくじ結果を保存し、引いた日時（JST）を返す。"""
        now = _now_jst_str()
        with self._lock:
            if self._closed:
                return now
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO omikuji_history (
                        guild_id, user_id, drawn_date, result_name, drawn_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (guild_id, user_id, today_jst, result_name, now),
                )
        return now

    def reset_omikuji_cooldown(self, guild_id: int, user_id: int) -> bool:
        """デバッグ用：指定ユーザーのおみくじクールダウン（本日の記録）をリセットする。"""
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    "DELETE FROM omikuji_history WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
                return cur.rowcount > 0

    # --- ルーレット機能 ---

    def create_roulette(
        self,
        guild_id: int,
        channel_id: int,
        owner_id: int,
        title: str,
        max_per_user: int,
        max_length: int,
        deadline_ts: int,
        description: str = "",
    ) -> RouletteRecord:
        with self._lock:
            if self._closed:
                return RouletteRecord(id=0, guild_id=guild_id, channel_id=channel_id, message_id=0, owner_id=owner_id, title=title, max_per_user=max_per_user, max_length=max_length, deadline_ts=deadline_ts, description=description, status='closed')
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    """
                    INSERT INTO roulettes (
                        guild_id, channel_id, owner_id, title, max_per_user, max_length, deadline_ts, description, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')
                    """,
                    (guild_id, channel_id, owner_id, title, max_per_user, max_length, deadline_ts, description),
                )
                rid = int(cur.lastrowid)
        return RouletteRecord(
            id=rid,
            guild_id=guild_id,
            channel_id=channel_id,
            message_id=0,
            owner_id=owner_id,
            title=title,
            max_per_user=max_per_user,
            max_length=max_length,
            deadline_ts=deadline_ts,
            description=description,
            status="open",
        )

    def set_roulette_message_id(self, roulette_id: int, message_id: int) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    "UPDATE roulettes SET message_id = ? WHERE id = ?",
                    (message_id, roulette_id),
                )

    def set_roulette_status(self, roulette_id: int, status: str) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    "UPDATE roulettes SET status = ? WHERE id = ?",
                    (status, roulette_id),
                )

    def try_claim_roulette_status(
        self,
        roulette_id: int,
        expected_statuses: tuple[str, ...],
        new_status: str,
    ) -> bool:
        """ルーレットのステータスが expected_statuses に一致する場合のみ原子的に更新する。"""
        if not expected_statuses:
            return False
        placeholders = ",".join("?" for _ in expected_statuses)
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    f"""
                    UPDATE roulettes
                    SET status = ?
                    WHERE id = ? AND status IN ({placeholders})
                    """,
                    (new_status, roulette_id, *expected_statuses),
                )
                return (cur.rowcount or 0) > 0

    def get_roulette(self, roulette_id: int) -> RouletteRecord | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT * FROM roulettes WHERE id = ?",
                (roulette_id,),
            ).fetchone()
        if row is None:
            return None
        return RouletteRecord(
            id=int(row["id"]),
            guild_id=int(row["guild_id"]),
            channel_id=int(row["channel_id"]),
            message_id=int(row["message_id"]),
            owner_id=int(row["owner_id"]),
            title=str(row["title"]) if "title" in row.keys() else "",
            max_per_user=int(row["max_per_user"]),
            max_length=int(row["max_length"]),
            deadline_ts=int(row["deadline_ts"]),
            description=str(row["description"]),
            status=str(row["status"]),
        )

    def list_roulettes_by_guild(
        self, guild_id: int, *, status: str | None = None
    ) -> list[RouletteRecord]:
        with self._lock:
            if self._closed:
                return []
            if status is not None:
                rows = self._conn.execute(
                    "SELECT * FROM roulettes WHERE guild_id = ? AND status = ? ORDER BY id DESC",
                    (guild_id, status),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM roulettes WHERE guild_id = ? ORDER BY id DESC",
                    (guild_id,),
                ).fetchall()
        return [
            RouletteRecord(
                id=int(r["id"]),
                guild_id=int(r["guild_id"]),
                channel_id=int(r["channel_id"]),
                message_id=int(r["message_id"]),
                owner_id=int(r["owner_id"]),
                title=str(r["title"]) if "title" in r.keys() else "",
                max_per_user=int(r["max_per_user"]),
                max_length=int(r["max_length"]),
                deadline_ts=int(r["deadline_ts"]),
                description=str(r["description"]),
                status=str(r["status"]),
            )
            for r in rows
        ]

    def list_expired_open_roulettes(self, now_ts: int) -> list[RouletteRecord]:
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                "SELECT * FROM roulettes WHERE status = 'open' AND deadline_ts <= ?",
                (now_ts,),
            ).fetchall()
        return [
            RouletteRecord(
                id=int(r["id"]),
                guild_id=int(r["guild_id"]),
                channel_id=int(r["channel_id"]),
                message_id=int(r["message_id"]),
                owner_id=int(r["owner_id"]),
                title=str(r["title"]) if "title" in r.keys() else "",
                max_per_user=int(r["max_per_user"]),
                max_length=int(r["max_length"]),
                deadline_ts=int(r["deadline_ts"]),
                description=str(r["description"]),
                status=str(r["status"]),
            )
            for r in rows
        ]

    def reset_running_elimination_roulettes(self) -> int:
        """再起動時に脱落選抜中で宙吊りになったルーレットを waiting_start へ復旧する。"""
        with self._lock:
            if self._closed:
                return 0
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    "UPDATE roulettes SET status = 'waiting_start' WHERE status = 'running_elimination'"
                )
                return cur.rowcount or 0

    def delete_roulette(self, roulette_id: int) -> bool:
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                self._conn.execute(
                    "DELETE FROM roulette_candidates WHERE roulette_id = ?",
                    (roulette_id,),
                )
                cur = self._conn.execute(
                    "DELETE FROM roulettes WHERE id = ?",
                    (roulette_id,),
                )
                return cur.rowcount > 0

    def add_roulette_candidate(
        self, roulette_id: int, user_id: int, text: str
    ) -> RouletteCandidateRecord:
        with self._lock:
            if self._closed:
                return RouletteCandidateRecord(id=0, roulette_id=roulette_id, user_id=user_id, text=text)
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    "INSERT INTO roulette_candidates (roulette_id, user_id, text) VALUES (?, ?, ?)",
                    (roulette_id, user_id, text),
                )
                cid = int(cur.lastrowid)
        return RouletteCandidateRecord(
            id=cid, roulette_id=roulette_id, user_id=user_id, text=text
        )

    def list_roulette_candidates(
        self, roulette_id: int, *, user_id: int | None = None
    ) -> list[RouletteCandidateRecord]:
        with self._lock:
            if self._closed:
                return []
            if user_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM roulette_candidates WHERE roulette_id = ? AND user_id = ? ORDER BY id ASC",
                    (roulette_id, user_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM roulette_candidates WHERE roulette_id = ? ORDER BY id ASC",
                    (roulette_id,),
                ).fetchall()
        return [
            RouletteCandidateRecord(
                id=int(r["id"]),
                roulette_id=int(r["roulette_id"]),
                user_id=int(r["user_id"]),
                text=str(r["text"]),
            )
            for r in rows
        ]

    def delete_roulette_candidate(self, candidate_id: int) -> bool:
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                cur = self._conn.execute(
                    "DELETE FROM roulette_candidates WHERE id = ?",
                    (candidate_id,),
                )
                return cur.rowcount > 0

    # --- Bump / Up 通知設定・リマインダー ---

    def get_bump_notify_settings(self, guild_id: int) -> BumpNotifySettings:
        with self._lock:
            if self._closed:
                return BumpNotifySettings(guild_id=guild_id)
            return self._get_bump_notify_settings_locked(guild_id)

    def _get_bump_notify_settings_locked(self, guild_id: int) -> BumpNotifySettings:
        cached = self._bump_settings_cache.get(guild_id)
        if cached is not None:
            return cached
        row = self._conn.execute(
            """
            SELECT guild_id, channel_id, role_id, bump_enabled, up_enabled,
                   bump_delay_minutes, up_delay_minutes, bump_bot_id, up_bot_id,
                   dicoall_enabled, dcafe_enabled,
                   dicoall_delay_minutes, dcafe_delay_minutes,
                   dicoall_bot_id, dcafe_bot_id
            FROM bump_notify_settings
            WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchone()
        if row is None:
            result = BumpNotifySettings(guild_id=guild_id)
        else:
            result = BumpNotifySettings(
                guild_id=int(row["guild_id"]),
                channel_id=int(row["channel_id"]) if row["channel_id"] is not None else None,
                role_id=int(row["role_id"]) if row["role_id"] is not None else None,
                bump_enabled=bool(row["bump_enabled"]),
                up_enabled=bool(row["up_enabled"]),
                bump_delay_minutes=max(1, int(row["bump_delay_minutes"])),
                up_delay_minutes=max(1, int(row["up_delay_minutes"])),
                bump_bot_id=int(row["bump_bot_id"]),
                up_bot_id=int(row["up_bot_id"]),
                dicoall_enabled=bool(row["dicoall_enabled"]),
                dcafe_enabled=bool(row["dcafe_enabled"]),
                dicoall_delay_minutes=max(1, int(row["dicoall_delay_minutes"])),
                dcafe_delay_minutes=max(1, int(row["dcafe_delay_minutes"])),
                dicoall_bot_id=int(row["dicoall_bot_id"]),
                dcafe_bot_id=int(row["dcafe_bot_id"]),
            )
        if len(self._bump_settings_cache) >= 2000:
            self._bump_settings_cache.clear()
        self._bump_settings_cache[guild_id] = result
        return result

    def update_bump_notify_settings(
        self,
        guild_id: int,
        *,
        channel_id: int | None | object = _UNSET,
        role_id: int | None | object = _UNSET,
        bump_enabled: bool | None = None,
        up_enabled: bool | None = None,
        bump_delay_minutes: int | None = None,
        up_delay_minutes: int | None = None,
        bump_bot_id: int | None = None,
        up_bot_id: int | None = None,
        dicoall_enabled: bool | None = None,
        dcafe_enabled: bool | None = None,
        dicoall_delay_minutes: int | None = None,
        dcafe_delay_minutes: int | None = None,
        dicoall_bot_id: int | None = None,
        dcafe_bot_id: int | None = None,
    ) -> BumpNotifySettings:
        with self._lock:
            if self._closed:
                return BumpNotifySettings(guild_id=guild_id)
            with self._immediate_tx_locked():
                current = self._get_bump_notify_settings_locked(guild_id)
                next_channel = (
                    current.channel_id
                    if channel_id is _UNSET
                    else (int(channel_id) if channel_id is not None else None)
                )
                next_role = (
                    current.role_id
                    if role_id is _UNSET
                    else (int(role_id) if role_id is not None else None)
                )
                next_bump_enabled = (
                    current.bump_enabled if bump_enabled is None else bool(bump_enabled)
                )
                next_up_enabled = (
                    current.up_enabled if up_enabled is None else bool(up_enabled)
                )
                next_bump_delay = (
                    current.bump_delay_minutes
                    if bump_delay_minutes is None
                    else max(1, int(bump_delay_minutes))
                )
                next_up_delay = (
                    current.up_delay_minutes
                    if up_delay_minutes is None
                    else max(1, int(up_delay_minutes))
                )
                next_bump_bot = (
                    current.bump_bot_id if bump_bot_id is None else int(bump_bot_id)
                )
                next_up_bot = current.up_bot_id if up_bot_id is None else int(up_bot_id)
                next_dicoall_enabled = (
                    current.dicoall_enabled if dicoall_enabled is None else bool(dicoall_enabled)
                )
                next_dcafe_enabled = (
                    current.dcafe_enabled if dcafe_enabled is None else bool(dcafe_enabled)
                )
                next_dicoall_delay = (
                    current.dicoall_delay_minutes
                    if dicoall_delay_minutes is None
                    else max(1, int(dicoall_delay_minutes))
                )
                next_dcafe_delay = (
                    current.dcafe_delay_minutes
                    if dcafe_delay_minutes is None
                    else max(1, int(dcafe_delay_minutes))
                )
                next_dicoall_bot = (
                    current.dicoall_bot_id if dicoall_bot_id is None else int(dicoall_bot_id)
                )
                next_dcafe_bot = (
                    current.dcafe_bot_id if dcafe_bot_id is None else int(dcafe_bot_id)
                )

                self._conn.execute(
                    """
                    INSERT INTO bump_notify_settings (
                        guild_id, channel_id, role_id, bump_enabled, up_enabled,
                        bump_delay_minutes, up_delay_minutes, bump_bot_id, up_bot_id,
                        dicoall_enabled, dcafe_enabled,
                        dicoall_delay_minutes, dcafe_delay_minutes,
                        dicoall_bot_id, dcafe_bot_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        channel_id = excluded.channel_id,
                        role_id = excluded.role_id,
                        bump_enabled = excluded.bump_enabled,
                        up_enabled = excluded.up_enabled,
                        bump_delay_minutes = excluded.bump_delay_minutes,
                        up_delay_minutes = excluded.up_delay_minutes,
                        bump_bot_id = excluded.bump_bot_id,
                        up_bot_id = excluded.up_bot_id,
                        dicoall_enabled = excluded.dicoall_enabled,
                        dcafe_enabled = excluded.dcafe_enabled,
                        dicoall_delay_minutes = excluded.dicoall_delay_minutes,
                        dcafe_delay_minutes = excluded.dcafe_delay_minutes,
                        dicoall_bot_id = excluded.dicoall_bot_id,
                        dcafe_bot_id = excluded.dcafe_bot_id
                    """,
                    (
                        guild_id,
                        next_channel,
                        next_role,
                        int(next_bump_enabled),
                        int(next_up_enabled),
                        next_bump_delay,
                        next_up_delay,
                        next_bump_bot,
                        next_up_bot,
                        int(next_dicoall_enabled),
                        int(next_dcafe_enabled),
                        next_dicoall_delay,
                        next_dcafe_delay,
                        next_dicoall_bot,
                        next_dcafe_bot,
                    ),
                )
            self._bump_settings_cache.pop(guild_id, None)
            return self._get_bump_notify_settings_locked(guild_id)

    def record_bump_notified_at(
        self, guild_id: int, command_type: str, notified_at: float
    ) -> None:
        """最後に Bump/Up 通知を送信した時刻を記録する。"""
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO bump_notify_last_notified (guild_id, command_type, notified_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, command_type) DO UPDATE SET
                        notified_at = excluded.notified_at
                    """,
                    (guild_id, command_type, float(notified_at)),
                )

    def consume_bump_notified_at(
        self, guild_id: int, command_type: str
    ) -> float | None:
        """最後に Bump/Up 通知を送信した時刻を取得し、1回分消費して削除する。"""
        with self._lock:
            if self._closed:
                return None
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    """
                    SELECT notified_at
                    FROM bump_notify_last_notified
                    WHERE guild_id = ? AND command_type = ?
                    """,
                    (guild_id, command_type),
                ).fetchone()
                if row is None:
                    return None
                self._conn.execute(
                    """
                    DELETE FROM bump_notify_last_notified
                    WHERE guild_id = ? AND command_type = ?
                    """,
                    (guild_id, command_type),
                )
                return float(row["notified_at"])

    def record_bump_rta(
        self,
        guild_id: int,
        user_id: int,
        command_type: str,
        elapsed_seconds: float,
    ) -> tuple[bool, float]:
        """Bump RTA 記録を保存し、(自己ベスト更新か, 現在の自己ベスト秒) を返す。"""
        raw_elapsed = float(elapsed_seconds)
        if not math.isfinite(raw_elapsed):
            raise ValueError("elapsed_seconds must be finite")
        elapsed = max(0.0, raw_elapsed)
        now_ts = time.time()
        with self._lock:
            if self._closed:
                return (False, elapsed)
            with self._immediate_tx_locked():
                row = self._conn.execute(
                    """
                    SELECT best_seconds, best_command_type, rta_count
                    FROM bump_rta_records
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (guild_id, user_id),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO bump_rta_records (
                            guild_id, user_id, best_seconds, best_command_type, rta_count, updated_at
                        )
                        VALUES (?, ?, ?, ?, 1, ?)
                        """,
                        (guild_id, user_id, elapsed, command_type, now_ts),
                    )
                    return True, elapsed

                prev_best = float(row["best_seconds"])
                is_new_best = elapsed < prev_best
                next_best = elapsed if is_new_best else prev_best
                next_cmd = command_type if is_new_best else str(row["best_command_type"])
                next_count = int(row["rta_count"]) + 1
                self._conn.execute(
                    """
                    UPDATE bump_rta_records
                    SET best_seconds = ?,
                        best_command_type = ?,
                        rta_count = ?,
                        updated_at = ?
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (next_best, next_cmd, next_count, now_ts, guild_id, user_id),
                )
                return is_new_best, next_best

    def get_bump_rta_leaderboard(
        self, guild_id: int, limit: int = 10
    ) -> list[tuple[int, float, str, int]]:
        """指定ギルドの Bump RTA 最速ランキングを返す。"""
        with self._lock:
            if self._closed:
                return []
            rows = self._conn.execute(
                """
                SELECT user_id, best_seconds, best_command_type, rta_count
                FROM bump_rta_records
                WHERE guild_id = ?
                ORDER BY best_seconds ASC, rta_count DESC
                LIMIT ?
                """,
                (guild_id, max(1, int(limit))),
            ).fetchall()
            return [
                (
                    int(row["user_id"]),
                    float(row["best_seconds"]),
                    str(row["best_command_type"]),
                    int(row["rta_count"]),
                )
                for row in rows
            ]

    def get_bump_rta_user_rank(
        self, guild_id: int, user_id: int
    ) -> tuple[int, float, str, int] | None:
        """指定ユーザーの Bump RTA 順位 (1始まり) と記録を返す。"""
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                """
                SELECT best_seconds, best_command_type, rta_count
                FROM bump_rta_records
                WHERE guild_id = ? AND user_id = ?
                """,
                (guild_id, user_id),
            ).fetchone()
            if row is None:
                return None
            best_sec = float(row["best_seconds"])
            cmd_type = str(row["best_command_type"])
            rta_count = int(row["rta_count"])
            rank_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM bump_rta_records
                WHERE guild_id = ?
                  AND (best_seconds < ? OR (best_seconds = ? AND rta_count > ?))
                """,
                (guild_id, best_sec, best_sec, rta_count),
            ).fetchone()
            rank = (int(rank_row["cnt"]) if rank_row is not None else 0) + 1
            return rank, best_sec, cmd_type, rta_count

    def upsert_bump_reminder(
        self,
        guild_id: int,
        command_type: str,
        channel_id: int,
        user_id: int,
        notify_at: float,
        created_at: float | None = None,
    ) -> BumpReminderRecord:
        now_ts = float(created_at if created_at is not None else datetime.now(timezone.utc).timestamp())
        with self._lock:
            if self._closed:
                return BumpReminderRecord(guild_id=guild_id, command_type=command_type, channel_id=channel_id, user_id=user_id, notify_at=float(notify_at), created_at=now_ts)
            with self._immediate_tx_locked():
                self._conn.execute(
                    """
                    INSERT INTO bump_reminders (
                        guild_id, command_type, channel_id, user_id, notify_at, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, command_type) DO UPDATE SET
                        channel_id = excluded.channel_id,
                        user_id = excluded.user_id,
                        notify_at = excluded.notify_at,
                        created_at = excluded.created_at
                    """,
                    (guild_id, command_type, channel_id, user_id, float(notify_at), now_ts),
                )
        return BumpReminderRecord(
            guild_id=guild_id,
            command_type=command_type,
            channel_id=channel_id,
            user_id=user_id,
            notify_at=float(notify_at),
            created_at=now_ts,
        )

    def get_bump_reminder(
        self, guild_id: int, command_type: str
    ) -> BumpReminderRecord | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                """
                SELECT guild_id, command_type, channel_id, user_id, notify_at, created_at
                FROM bump_reminders
                WHERE guild_id = ? AND command_type = ?
                """,
                (guild_id, command_type),
            ).fetchone()
        if row is None:
            return None
        return BumpReminderRecord(
            guild_id=int(row["guild_id"]),
            command_type=str(row["command_type"]),
            channel_id=int(row["channel_id"]),
            user_id=int(row["user_id"]),
            notify_at=float(row["notify_at"]),
            created_at=float(row["created_at"]),
        )

    def list_bump_reminders(
        self, guild_id: int | None = None
    ) -> list[BumpReminderRecord]:
        with self._lock:
            if self._closed:
                return []
            if guild_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT guild_id, command_type, channel_id, user_id, notify_at, created_at
                    FROM bump_reminders
                    WHERE guild_id = ?
                    ORDER BY notify_at ASC
                    """,
                    (guild_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT guild_id, command_type, channel_id, user_id, notify_at, created_at
                    FROM bump_reminders
                    ORDER BY notify_at ASC
                    """
                ).fetchall()
        return [
            BumpReminderRecord(
                guild_id=int(r["guild_id"]),
                command_type=str(r["command_type"]),
                channel_id=int(r["channel_id"]),
                user_id=int(r["user_id"]),
                notify_at=float(r["notify_at"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def delete_bump_reminder(
        self,
        guild_id: int,
        command_type: str,
        *,
        expected_notify_at: float | None = None,
    ) -> bool:
        with self._lock:
            if self._closed:
                return False
            with self._immediate_tx_locked():
                if expected_notify_at is not None:
                    cur = self._conn.execute(
                        "DELETE FROM bump_reminders WHERE guild_id = ? AND command_type = ? AND ABS(notify_at - ?) <= 1e-6",
                        (guild_id, command_type, float(expected_notify_at)),
                    )
                else:
                    cur = self._conn.execute(
                        "DELETE FROM bump_reminders WHERE guild_id = ? AND command_type = ?",
                        (guild_id, command_type),
                    )
                return cur.rowcount > 0

    # --- プロキシランチャー永続化 ---

    def set_proxy_launcher(self, channel_id: int, message_id: int | None) -> None:
        with self._lock:
            if self._closed:
                return
            with self._immediate_tx_locked():
                if message_id is None:
                    self._conn.execute(
                        "DELETE FROM proxy_launchers WHERE channel_id = ?",
                        (channel_id,),
                    )
                else:
                    self._conn.execute(
                        """
                        INSERT INTO proxy_launchers (channel_id, message_id)
                        VALUES (?, ?)
                        ON CONFLICT(channel_id) DO UPDATE SET message_id = excluded.message_id
                        """,
                        (channel_id, int(message_id)),
                    )

    def get_proxy_launcher(self, channel_id: int) -> int | None:
        with self._lock:
            if self._closed:
                return None
            row = self._conn.execute(
                "SELECT message_id FROM proxy_launchers WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        return int(row["message_id"]) if row is not None else None

    def get_all_proxy_launchers(self) -> dict[int, int]:
        with self._lock:
            if self._closed:
                return {}
            rows = self._conn.execute(
                "SELECT channel_id, message_id FROM proxy_launchers"
            ).fetchall()
        return {int(r["channel_id"]): int(r["message_id"]) for r in rows}
