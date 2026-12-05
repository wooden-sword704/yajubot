"""標準出力およびファイル向けのロギング設定モジュール。"""

from __future__ import annotations

import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
DEFAULT_LOG_FILE = Path("logs/yajubot.log")
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_LOG_BACKUP_COUNT = 5
STDOUT_LOCK = threading.RLock()


class _LockedStreamHandler(logging.StreamHandler):
    """共有ロック `STDOUT_LOCK` を使って標準出力への書き込みを直列化するハンドラ。"""

    def createLock(self) -> None:
        self.lock = STDOUT_LOCK


def setup_logging(
    log_level: str = "INFO",
    log_file: Path | str | None = None,
) -> None:
    """アプリケーション全体および discord.py のログ出力を設定する。"""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    stream_handler = _LockedStreamHandler(stream=sys.stdout)
    stream_handler.setFormatter(formatter)
    handlers: list[logging.Handler] = [stream_handler]

    if log_file is None:
        raw_env = os.environ.get("LOG_FILE")
        target_path: Path | None = (
            DEFAULT_LOG_FILE
            if raw_env is None
            else (
                None
                if raw_env.strip().lower() in ("", "none", "off", "false", "0")
                else Path(raw_env.strip())
            )
        )
    else:
        target_path = Path(log_file) if str(log_file).strip() else None

    file_handler_error: OSError | None = None
    if target_path is not None:
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                target_path,
                maxBytes=DEFAULT_LOG_MAX_BYTES,
                backupCount=DEFAULT_LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            handlers.append(file_handler)
        except OSError as exc:
            file_handler_error = exc

    logging.basicConfig(
        level=numeric_level,
        handlers=handlers,
        force=True,
    )

    if file_handler_error is not None:
        logging.getLogger(__name__).warning(
            "ログファイル '%s' を開けないため標準出力のみで続行します: %s",
            target_path,
            file_handler_error,
        )

    # HTTP/Gateway の詳細ログは DEBUG 指定時のみ INFO 相当まで出し、通常時は静かに保つ
    discord_transport_level = (
        logging.INFO if numeric_level <= logging.DEBUG else logging.WARNING
    )
    logging.getLogger("discord.http").setLevel(discord_transport_level)
    logging.getLogger("discord.gateway").setLevel(discord_transport_level)
