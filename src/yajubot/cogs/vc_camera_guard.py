"""VC でカメラがオンになったメンバーを即座に切断し、VC チャットへ警告を送信する Cog。"""

from __future__ import annotations

import logging
import time

import aiohttp
import discord
from discord.ext import commands

from yajubot.bot import YajuBot
from yajubot.ratelimit import retry_on_ratelimit, safe_discord_call

logger = logging.getLogger(__name__)


class VcCameraGuardCog(commands.Cog):
    """VC のカメラオンを検知して即座に VC から切断する Cog。"""

    WARNING_COOLDOWN_SECONDS = 30.0

    def __init__(self, bot: YajuBot) -> None:
        self.bot = bot
        self._warn_cooldowns: dict[tuple[int, int], float] = {}

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return
        vc = after.channel
        if vc is None:
            return
        if not after.self_video:
            return
        if before.self_video and before.channel == after.channel:
            return

        disconnected = False

        async def _disconnect_if_still_video() -> None:
            nonlocal disconnected
            cur_voice = member.voice
            if cur_voice is None or not cur_voice.self_video:
                return
            await member.move_to(
                None, reason="VCでカメラがオンになったため自動切断"
            )
            disconnected = True

        try:
            await retry_on_ratelimit(
                _disconnect_if_still_video,
                context="vc_camera_guard.move_to",
                retry_network_errors=False,
            )
        except discord.Forbidden:
            logger.warning(
                "VC からの切断権限（メンバーを移動）がありません: guild=%s user=%s",
                member.guild.id,
                member.id,
            )
            return
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, TimeoutError) as exc:
            logger.warning("VC からの切断に失敗しました: %s", exc)
            return

        if not disconnected:
            return
        now = time.monotonic()
        key = (member.guild.id, member.id)
        last_warn = self._warn_cooldowns.get(key)
        if last_warn is not None and (now - last_warn) < self.WARNING_COOLDOWN_SECONDS:
            return
        self._warn_cooldowns[key] = now
        if len(self._warn_cooldowns) > 500:
            cutoff = now - self.WARNING_COOLDOWN_SECONDS
            self._warn_cooldowns = {k: v for k, v in self._warn_cooldowns.items() if v >= cutoff}
        await safe_discord_call(
            lambda: vc.send(
                f"{member.mention} カメラをオンにしたため、VCから切断したゾ！（カメラはオフにしてから入り直してくれよな～）"
            ),
            context="vc_camera_guard.vc_send",
            retry_network_errors=False,
        )


async def setup(bot: YajuBot) -> None:
    await bot.add_cog(VcCameraGuardCog(bot))
