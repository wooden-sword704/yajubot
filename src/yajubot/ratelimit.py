"""Discord API のレート制限（429 / discord.RateLimited）および一時的エラーに対する共通リトライ・判定ヘルパー。"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from typing import TypeVar

import aiohttp
import discord
from discord import app_commands

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_MAX_ATTEMPTS: int = 3
DEFAULT_MAX_RETRY_WAIT: float = 15.0
MAX_WAITABLE_RETRY_AFTER: float = 15.0


def is_ratelimited_error(error: BaseException) -> bool:
    """発生した例外がレート制限（429 / RateLimited / CommandOnCooldown）であるかを判定する。"""
    if isinstance(error, (discord.RateLimited, app_commands.CommandOnCooldown)):
        return True
    if isinstance(error, discord.HTTPException) and getattr(error, "status", None) == 429:
        return True
    return False


def extract_retry_after(error: BaseException) -> float | None:
    """レート制限例外から待機秒数（retry_after）を抽出する。"""
    if isinstance(error, (discord.RateLimited, app_commands.CommandOnCooldown)):
        val = getattr(error, "retry_after", None)
        if val is not None:
            try:
                fval = float(val)
                return fval if math.isfinite(fval) else None
            except (ValueError, TypeError):
                return None
        return None
    if isinstance(error, discord.HTTPException) and getattr(error, "status", None) == 429:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None) if response is not None else None
        if headers:
            raw = headers.get("Retry-After") or headers.get("X-RateLimit-Reset-After")
            if raw is not None:
                try:
                    fval = float(raw)
                    return fval if math.isfinite(fval) else None
                except (ValueError, TypeError):
                    pass
    return None


def format_ratelimit_message(
    error: BaseException | None = None,
    retry_after: float | None = None,
) -> str:
    """レート制限時のユーザー向け通知メッセージを生成する。"""
    if retry_after is None and error is not None:
        retry_after = extract_retry_after(error)
    if retry_after is not None and math.isfinite(retry_after) and retry_after > 0:
        return f"レート制限冷えてるか～？あと {retry_after:.1f} 秒待ってからやり直してくれよな～頼むよ～"
    return "レート制限冷えてるか～？ちょっと待ってからやり直してくれよな～頼むよ～"


def _is_retryable_discord_error(
    error: BaseException,
    *,
    retry_network_errors: bool = True,
    max_wait: float = MAX_WAITABLE_RETRY_AFTER,
) -> tuple[bool, float]:
    """リトライ可能なレート制限・5xx一時エラーか判定し、(可否, 待機秒数) を返す。"""
    if not math.isfinite(max_wait) or max_wait <= 0:
        return False, 0.0
    if is_ratelimited_error(error):
        ra = extract_retry_after(error)
        effective_max = min(MAX_WAITABLE_RETRY_AFTER, max_wait)
        if ra is not None and ra > effective_max:
            return False, ra
        delay = min(max(float(ra if ra is not None else 1.0), 0.25), effective_max)
        return True, delay
    if not retry_network_errors:
        return False, 0.0
    if isinstance(error, discord.HTTPException):
        status = getattr(error, "status", None)
        if isinstance(status, int) and 500 <= status < 600:
            return True, 0.75
    if isinstance(error, (aiohttp.ClientError, TimeoutError)):
        return True, 0.5
    return False, 0.0


async def retry_on_ratelimit(
    op: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    max_wait: float = DEFAULT_MAX_RETRY_WAIT,
    context: str = "",
    retry_network_errors: bool = True,
) -> T:
    """Discord API 呼び出しを実行し、レート制限・一時エラー時に待機して再試行する。"""
    attempts = max(1, max_attempts)
    op_timeout = max(max_wait + 15.0, 30.0)
    for attempt in range(1, attempts + 1):
        try:
            return await asyncio.wait_for(op(), timeout=op_timeout)
        except (
            discord.RateLimited,
            discord.HTTPException,
            aiohttp.ClientError,
            TimeoutError,
        ) as exc:
            retryable, delay = _is_retryable_discord_error(
                exc,
                retry_network_errors=retry_network_errors,
                max_wait=max_wait,
            )
            if not retryable or attempt >= attempts:
                raise
            wait_sec = min(delay, max_wait)
            logger.warning(
                "Discord API 一時エラー/レート制限のため %.2f 秒後に再試行します (%d/%d)%s: %s",
                wait_sec,
                attempt,
                attempts,
                f" [{context}]" if context else "",
                exc,
            )
            await asyncio.sleep(wait_sec)
    raise RuntimeError("unreachable")


async def safe_discord_call(
    op: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    max_wait: float = DEFAULT_MAX_RETRY_WAIT,
    default: T | None = None,
    context: str = "",
    retry_network_errors: bool = True,
) -> T | None:
    """`retry_on_ratelimit` 付きで実行し、回復不能な Discord/通信エラーを安全に吸収する。"""
    try:
        return await retry_on_ratelimit(
            op,
            max_attempts=max_attempts,
            max_wait=max_wait,
            context=context,
            retry_network_errors=retry_network_errors,
        )
    except (
        discord.NotFound,
        discord.Forbidden,
        discord.RateLimited,
        discord.HTTPException,
        aiohttp.ClientError,
        TimeoutError,
    ) as exc:
        logger.warning(
            "Discord API 呼び出しに失敗しました%s: %s",
            f" [{context}]" if context else "",
            exc,
        )
        return default
