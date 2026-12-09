"""監査修正（Pass 4〜8）の主要項目を検証する回帰テスト。"""

from __future__ import annotations

import asyncio
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from yajubot.cogs.proxy import send_audit_log
from yajubot.cogs.shinkei import CardState, DIFFICULTIES, ShinkeiBoardView, ShinkeiGame
from yajubot.cogs.stage_request import StageRequestCog, StageRequestView
from yajubot.debug_console import DebugConsoleController
from yajubot.ratelimit import retry_on_ratelimit
from yajubot.storage import ProxyStorage


class TestAuditFixesV5(unittest.IsolatedAsyncioTestCase):
    async def test_debug_console_run_coro_tracks_and_untracks_future(self) -> None:
        loop = asyncio.get_running_loop()
        bot = MagicMock()
        bot.loop = loop
        bot._closing = False
        bot.is_closed.return_value = False
        ctrl = DebugConsoleController(bot)

        async def _sample() -> int:
            await asyncio.sleep(0.01)
            return 42

        result = await asyncio.to_thread(ctrl._run_coro, _sample(), timeout=5.0)
        self.assertEqual(result, 42)
        await asyncio.sleep(0.02)
        self.assertEqual(len(ctrl._pending_futures), 0)
        self.assertEqual(len(ctrl._pending_tasks), 0)

    async def test_debug_console_wait_closed_unwinds_cancelled_task_and_rejects_new(self) -> None:
        loop = asyncio.get_running_loop()
        bot = MagicMock()
        bot.loop = loop
        bot._closing = False
        bot.is_closed.return_value = False
        ctrl = DebugConsoleController(bot)
        stop_event = threading.Event()
        ctrl._stop_event = stop_event

        unwound = False

        async def _slow_task() -> None:
            nonlocal unwound
            try:
                await asyncio.sleep(10.0)
            finally:
                await asyncio.sleep(0.02)
                unwound = True

        holder: dict[str, BaseException | None] = {"exc": None}

        def _submit() -> None:
            try:
                ctrl._run_coro(_slow_task(), timeout=5.0)
            except BaseException as exc:
                holder["exc"] = exc

        t = threading.Thread(target=_submit)
        t.start()
        await asyncio.sleep(0.05)

        await ctrl.wait_closed(timeout=0.05)
        self.assertTrue(ctrl.should_exit)
        self.assertTrue(stop_event.is_set())
        self.assertTrue(unwound)
        t.join(timeout=2.0)

        async def _noop() -> int:
            return 1

        with self.assertRaises(RuntimeError):
            ctrl._run_coro(_noop(), timeout=1.0)

    async def test_ratelimit_bounds_hanging_op_with_timeout(self) -> None:
        async def _hang() -> None:
            await asyncio.sleep(5.0)

        def _fake_wait_for(coro, *, timeout):
            coro.close()
            raise TimeoutError(f"simulated timeout ({timeout})")

        with self.assertRaises(TimeoutError):
            with patch(
                "yajubot.ratelimit.asyncio.wait_for",
                side_effect=_fake_wait_for,
            ) as mock_wf:
                await retry_on_ratelimit(
                    _hang,
                    max_attempts=1,
                    max_wait=1.0,
                    retry_network_errors=False,
                )
            mock_wf.assert_called_once()

    async def test_proxy_send_audit_log_blocks_foreign_guild_channel(self) -> None:
        storage = ProxyStorage(":memory:")
        try:
            storage.set_log_channel(100, 999)
            foreign_channel = MagicMock()
            foreign_channel.guild = MagicMock(id=200)
            foreign_channel.send = AsyncMock()

            bot = MagicMock()
            bot.storage = storage
            bot.get_channel.return_value = foreign_channel

            await send_audit_log(bot, 100, discord.Embed(title="test"))
            foreign_channel.send.assert_not_awaited()

            same_channel = MagicMock()
            same_channel.guild = MagicMock(id=100)
            same_channel.send = AsyncMock()
            bot.get_channel.return_value = same_channel

            await send_audit_log(bot, 100, discord.Embed(title="test"))
            same_channel.send.assert_awaited_once()
        finally:
            storage.close()

    async def test_shinkei_safe_defer_failure_aborts_card_click(self) -> None:
        diff = next(iter(DIFFICULTIES.values()))
        cards = [CardState(index=i, emoji=None) for i in range(diff.rows * diff.cols)]
        game = ShinkeiGame(
            guild_id=1,
            host_id=111,
            difficulty=diff,
            players=[111],
            cards=cards,
        )
        bot = MagicMock()
        view = ShinkeiBoardView(game, bot)

        interaction = MagicMock()
        interaction.user = MagicMock(id=111)
        interaction.message = MagicMock()
        interaction.response.is_done.return_value = False
        interaction.response.defer = AsyncMock(side_effect=TimeoutError("expired"))

        await view._handle_card_click(interaction, 0)
        self.assertIsNone(game.first_pick)
        self.assertEqual(game.moves, 0)
        view.stop()

    async def test_stage_request_approve_fetches_fresh_member_roles(self) -> None:
        bot = MagicMock()
        bot.storage = ProxyStorage(":memory:")
        try:
            bot.storage.set_stage_mod_roles(10, [555])
            cog = StageRequestCog(bot)
            view = StageRequestView(
                cog=cog,
                guild_id=10,
                stage_channel_id=20,
                requester_id=30,
                reason="test",
            )
            cog.add_pending(10, 30, view)

            stage_ch = MagicMock()
            stage_ch.id = 20

            cached_member = MagicMock()
            cached_member.voice = MagicMock(channel=stage_ch, suppress=True)
            cached_member.edit = AsyncMock()

            fresh_member = MagicMock()
            fresh_member.voice = None

            def _perms_for(m):
                p = MagicMock()
                p.request_to_speak = (m is cached_member)
                return p

            stage_ch.permissions_for.side_effect = _perms_for

            guild = MagicMock()
            guild.id = 10
            guild.owner_id = 999
            guild.get_member.return_value = cached_member
            guild.fetch_member = AsyncMock(return_value=fresh_member)

            mod_role = MagicMock(id=555)
            mod_user = MagicMock(spec=discord.Member)
            mod_user.id = 999
            mod_user.guild = guild
            mod_user.guild_permissions = MagicMock(administrator=True)
            mod_user.roles = [mod_role]

            interaction = MagicMock()
            interaction.guild = guild
            interaction.user = mod_user
            interaction.response.defer = AsyncMock()
            interaction.response.send_message = AsyncMock()
            interaction.edit_original_response = AsyncMock()
            interaction.followup.send = AsyncMock()

            await view.approve_button.callback(interaction)
            guild.fetch_member.assert_awaited_once_with(30)
            cached_member.edit.assert_not_awaited()
            self.assertTrue(view._handled)
            view.stop()
        finally:
            bot.storage.close()


if __name__ == "__main__":
    unittest.main()
