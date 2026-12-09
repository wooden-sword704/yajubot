"""yajubot パッケージのエントリーポイント。"""

from __future__ import annotations

import logging
import sys

import discord

from yajubot.config import ConfigError, load_config
from yajubot.logging_setup import STDOUT_LOCK, setup_logging


def _clear_module_webhook_caches() -> None:
    """インプロセス再起動時に旧セッションの Webhook キャッシュを破棄する。"""
    for mod_name, attr_name in (
        ("yajubot.cogs.proxy", "_PROXY_WEBHOOK_CACHE"),
        ("yajubot.cogs.binjou", "_BINJOU_WEBHOOK_CACHE"),
        ("yajubot.cogs.mur", "_MUR_WEBHOOK_CACHE"),
    ):
        mod = sys.modules.get(mod_name)
        cache = getattr(mod, attr_name, None) if mod is not None else None
        if isinstance(cache, dict):
            cache.clear()


def main() -> None:
    """設定を読み込み、Discord ボットを起動する。"""
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"設定エラー: {exc}", file=sys.stderr)
        sys.exit(1)

    from yajubot.bot import YajuBot
    from yajubot.debug_console import start_debug_console_thread

    setup_logging(config.log_level)
    logger = logging.getLogger(__name__)

    prev_console_thread: object | None = None
    while True:
        logger.info("yajubot を起動しています...")
        bot = YajuBot(config)
        if prev_console_thread is not None and getattr(prev_console_thread, "is_alive", lambda: False)():
            logger.warning("前回のデバッグコンソールスレッドが終了していないため、重複起動をスキップします。")
            console_handle = None
        else:
            console_handle = start_debug_console_thread(bot)
        try:
            bot.run(config.token, log_handler=None)
        except discord.LoginFailure:
            logger.error(
                "Discord へのログインに失敗しました。"
                ".env の DISCORD_TOKEN が正しいか確認してください。"
            )
            sys.exit(1)
        except discord.PrivilegedIntentsRequired:
            logger.error(
                "特権インテント（Message Content Intent）の許可が必要です。\n"
                "Discord Developer Portal の該当アプリ -> 'Bot' -> 'Privileged Gateway Intents' で\n"
                "'MESSAGE CONTENT INTENT' のスイッチをオンにして保存してください。"
            )
            sys.exit(1)
        finally:
            if console_handle is not None:
                thread, stop_event = console_handle
                stop_event.set()
                thread.join(timeout=8.0)
                prev_console_thread = thread if thread.is_alive() else None

        if not getattr(bot, "debug_restart_requested", False):
            break

        logger.info("デバッグコンソールからの指示により Bot を再起動します...")
        with STDOUT_LOCK:
            print("\n🔄 Bot を再起動しています...", flush=True)
        _clear_module_webhook_caches()
        try:
            config = load_config(override=True)
        except ConfigError as exc:
            logger.error("再起動時の設定読み込みに失敗しました: %s", exc)
            sys.exit(1)
        setup_logging(config.log_level)
