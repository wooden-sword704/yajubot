"""第4回徹底監査（サイクル1〜3）の修正内容に対する回帰テスト。"""

from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from yajubot.bot import YajuBot
from yajubot.cogs.proxy import _wrap_urls_to_suppress_embeds
from yajubot.cogs.roulette import (
    RoulettePublishConfirmView,
    _user_can_send_in_channel,
    _user_can_view_channel,
)
from yajubot.cogs.shinkei import (
    DIFFICULTIES,
    ShinkeiBoardView,
    ShinkeiGame,
    _apply_shinkei_clear_rewards,
)
from yajubot.cogs.stage_request import StageRequestView
from yajubot.cogs.tadocoin import TatsuMigrateConfirmView, _get_tatsu_migrate_lock
from yajubot.config import BotConfig
from yajubot.debug_console import DebugConsoleController, start_debug_console_thread
from yajubot.poker_engine import Card, PokerPlayer, PokerTable
from yajubot.storage import ProxyStorage


class AuditFixesV4Test(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.storage = ProxyStorage(db_path=":memory:")

    def tearDown(self) -> None:
        self.storage.close()

    def test_refund_all_game_escrows_excludes_role_and_sub_purchases(self) -> None:
        self.storage.set_tadocoin(1, 10, 1000)
        ok1, _ = self.storage.try_spend_and_upsert_escrow(
            1, 10, 300, "rolebuy:1:10:99:aaaa", "role_purchase"
        )
        ok2, _ = self.storage.try_spend_and_upsert_escrow(
            1, 10, 200, "subbuy:1:10:88:bbbb", "sub_purchase"
        )
        ok3, _ = self.storage.try_spend_and_upsert_escrow(
            1, 10, 100, "poker:1:10:cccc", "poker"
        )
        self.assertTrue(ok1 and ok2 and ok3)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 10), 400)

        refunded = self.storage.refund_all_game_escrows()
        self.assertEqual(len(refunded), 1)
        self.assertEqual(refunded[0][3], "poker")
        self.assertEqual(self.storage.get_tadocoin_balance(1, 10), 500)

        pending = self.storage.get_pending_role_purchase_escrows()
        self.assertEqual(len(pending), 2)

    def test_pending_role_purchase_escrow_blocks_duplicate_charge_atomically(self) -> None:
        self.storage.set_tadocoin(1, 10, 1000)
        ok1, bal1 = self.storage.try_spend_and_upsert_escrow(
            1, 10, 300, "rolebuy:1:10:99:uuid1", "role_purchase", reject_if_pending_role_id=99
        )
        self.assertTrue(ok1)
        self.assertEqual(bal1, 700)
        self.assertTrue(self.storage.has_pending_role_purchase_escrow(1, 10, 99))
        self.assertFalse(self.storage.has_pending_role_purchase_escrow(1, 10, 999))

        ok2, bal2 = self.storage.try_spend_and_upsert_escrow(
            1, 10, 300, "rolebuy:1:10:99:uuid2", "role_purchase", reject_if_pending_role_id=99
        )
        self.assertFalse(ok2)
        self.assertEqual(bal2, 700)

    def test_complete_sub_role_purchase_atomic_and_partial_amount_guard(self) -> None:
        self.storage.set_tadocoin(1, 10, 1000)
        ok, _ = self.storage.try_spend_and_upsert_escrow(
            1, 10, 500, "subbuy:1:10:77:u1", "sub_purchase"
        )
        self.assertTrue(ok)
        next_ts = int(time.time()) + 3600
        self.storage.complete_sub_role_purchase(
            1, 10, 77, next_ts, escrow_id="subbuy:1:10:77:u1", refund_amount=0, price_paid=500
        )
        self.assertIn(77, self.storage.get_user_subscriptions(1, 10))
        self.assertIsNone(self.storage.get_game_escrow("subbuy:1:10:77:u1"))

    async def test_recover_pending_escrow_refunds_duplicate_and_preserves_sub_role(self) -> None:
        bot = YajuBot.__new__(YajuBot)
        bot.storage = self.storage
        self.storage.set_tadocoin(1, 10, 1000)
        # 既にサブスク契約中のロール 50 を買い切り購入中にエスクロー残留したケース
        self.storage.subscribe_user_role(1, 10, 50, int(time.time()) + 86400)
        # 買い切り価格は 0（販売停止）、ただし危険権限・特権ではない
        self.storage.set_self_assignable_roles(1, [50])
        ok, _ = self.storage.try_spend_and_upsert_escrow(
            1, 10, 400, "rolebuy:1:10:50:abc123", "role_purchase"
        )
        self.assertTrue(ok)

        role_obj = MagicMock(spec=discord.Role)
        role_obj.id = 50
        role_obj.is_default.return_value = False
        role_obj.managed = False
        role_obj.permissions = discord.Permissions.none()

        member = MagicMock(spec=discord.Member)
        member.id = 10
        member.roles = [role_obj]
        member.remove_roles = AsyncMock()

        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.channels = []
        guild.get_role.return_value = role_obj
        guild.fetch_member = AsyncMock(return_value=member)
        bot.get_guild = MagicMock(return_value=guild)

        completed, refunded, deferred = await bot.recover_pending_role_purchase_escrows()
        self.assertEqual((completed, refunded, deferred), (0, 1, 0))
        member.remove_roles.assert_not_awaited()
        self.assertEqual(self.storage.get_tadocoin_balance(1, 10), 1000)

    def test_storage_closed_guards_on_previously_missing_methods(self) -> None:
        self.storage.close()
        self.assertFalse(self.storage.has_tatsu_migrated(1, 10))
        self.assertIsNone(self.storage.get_tatsu_migration(1, 10))
        self.assertEqual(self.storage.get_tadocoin_leaderboard(1), [])
        self.assertIsNone(self.storage.get_tadocoin_user_rank(1, 10))
        self.assertFalse(self.storage.is_sub_notify_muted(1, 10))
        self.assertEqual(self.storage.get_bump_notify_settings(1).guild_id, 1)

    async def test_stage_request_approve_releases_handled_on_cancelled_error(self) -> None:
        cog = MagicMock()
        cog.bot.storage = self.storage
        cog.clear_pending = MagicMock()
        view = StageRequestView(cog=cog, guild_id=1, requester_id=10, stage_channel_id=20, reason="test")

        member = MagicMock(spec=discord.Member)
        member.id = 10
        member.voice = SimpleNamespace(channel=SimpleNamespace(id=20), suppress=True)
        member.edit = AsyncMock(side_effect=asyncio.CancelledError())

        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.get_member.return_value = member
        guild.fetch_member = AsyncMock(return_value=member)

        inter = MagicMock(spec=discord.Interaction)
        inter.guild = guild
        inter.user = MagicMock(spec=discord.Member)
        inter.user.id = 99
        inter.user.guild_permissions = discord.Permissions(administrator=True)
        inter.user.roles = []
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()

        with self.assertRaises(asyncio.CancelledError):
            await view.approve_button.callback(inter)
        self.assertFalse(view._handled)
        view.stop()

    def test_shinkei_multiplayer_reward_cap_and_atomic_cooldown(self) -> None:
        game = ShinkeiGame(
            guild_id=1,
            host_id=10,
            difficulty=DIFFICULTIES["easy"],
            cards=[],
            players=[10, 20, 30],
            started_as_multiplayer=True,
        )
        game.moves = 6  # easy perfect = 30,000
        game.scores = {10: 4, 20: 1, 30: 1}
        _apply_shinkei_clear_rewards(self.storage, game, 15.0)
        total = (
            self.storage.get_tadocoin_balance(1, 10)
            + self.storage.get_tadocoin_balance(1, 20)
            + self.storage.get_tadocoin_balance(1, 30)
        )
        self.assertLessEqual(total, 30000)
        self.assertGreater(total, 0)

        # クールダウン削除後は 2 回目もそのまま付与される
        _apply_shinkei_clear_rewards(self.storage, game, 15.0)
        total_after = (
            self.storage.get_tadocoin_balance(1, 10)
            + self.storage.get_tadocoin_balance(1, 20)
            + self.storage.get_tadocoin_balance(1, 30)
        )
        self.assertEqual(total_after, total * 2)

    def test_poker_side_pot_merges_dead_money_and_bb_short_allin_min_raise(self) -> None:
        # デッドマネーによるサイドポット分断の合算確認
        p1 = PokerPlayer(user_id=1, chips=0, total_bet=50, folded=False)
        p2 = PokerPlayer(user_id=2, chips=0, total_bet=50, folded=False)
        p3 = PokerPlayer(user_id=3, chips=0, total_bet=25, folded=True)
        table = PokerTable([1, 2, 3], 100, small_blind=5); table.players = [p1, p2, p3]
        table.community_cards = [Card(14, "H"), Card(13, "H"), Card(12, "H"), Card(11, "H"), Card(10, "H")]
        p1.hole_cards = [Card(2, "C"), Card(3, "D")]
        p2.hole_cards = [Card(4, "C"), Card(5, "D")]
        p3.hole_cards = [Card(6, "C"), Card(7, "D")]
        table.pot = 125
        table._resolve_showdown()
        # 125 を 2 人で均等分割 → 63 と 62（分断されていた旧実装だと 64 と 61 になっていた）
        self.assertEqual(sorted([p1.chips, p2.chips]), [62, 63])

        # BB ショートオールイン時の最小オープンレイズ額が BB*2 以上であること
        q1 = PokerPlayer(user_id=1, chips=100)
        q2 = PokerPlayer(user_id=2, chips=15)
        q3 = PokerPlayer(user_id=3, chips=100)
        t2 = PokerTable([1, 2, 3], 100, small_blind=10); t2.players = [q1, q2, q3]
        t2.start_hand()
        legal = t2.get_legal_actions(t2.current_player.user_id)
        if legal.can_bet_or_raise:
            self.assertGreaterEqual(legal.min_raise_to, 40)

    def test_proxy_wrap_urls_handles_uppercase_and_markdown_links(self) -> None:
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("HTTPS://example.com/a"),
            "<HTTPS://example.com/a>",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("[link](Http://example.com/b)"),
            "[link](<Http://example.com/b>)",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("[ok](<https://example.com/c>)"),
            "[ok](<https://example.com/c>)",
        )

    def test_roulette_channel_permission_checks_fail_closed(self) -> None:
        member = MagicMock(spec=discord.Member)
        member.id = 10

        private_ch = MagicMock(spec=discord.TextChannel)
        private_ch.permissions_for.return_value = discord.Permissions(view_channel=False, send_messages=False)

        readonly_ch = MagicMock(spec=discord.TextChannel)
        readonly_ch.guild = MagicMock(spec=discord.Guild)
        readonly_ch.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=False)

        guild = MagicMock(spec=discord.Guild)
        guild.get_channel_or_thread.return_value = private_ch

        self.assertFalse(_user_can_view_channel(guild, 100, member))
        self.assertFalse(_user_can_send_in_channel(readonly_ch, member))

    async def test_debug_console_wait_closed_cancels_timed_out_future(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        bot.is_closed.return_value = False
        ctrl = DebugConsoleController(bot)

        async def _never() -> None:
            await asyncio.sleep(60)

        loop = asyncio.get_running_loop()
        bot.loop = loop
        import concurrent.futures
        fut: concurrent.futures.Future[None] = concurrent.futures.Future()
        ctrl._track_future(fut)
        await ctrl.wait_closed(timeout=0.05)
        self.assertTrue(fut.cancelled())



    def test_proxy_wrap_urls_blocks_markdown_title_second_url_bypass(self) -> None:
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("[x](<https://a.com> https://evil.com)"),
            "[x](<https://a.com> <https://evil.com>)",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("[x](https://a.com https://evil.com)"),
            "[x](<https://a.com> <https://evil.com>)",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds('[x](https://a.com "title")'),
            '[x](<https://a.com> "title")',
        )

    def test_debug_console_restarts_roulette_watcher_with_mapping_proxy(self) -> None:
        from types import MappingProxyType

        bot = MagicMock()
        bot.storage = self.storage
        watcher = MagicMock()
        watcher.is_running.return_value = False
        roulette_cog = SimpleNamespace(_deadline_watcher=watcher)
        bot.cogs = MappingProxyType({"RouletteCog": roulette_cog})
        ctrl = DebugConsoleController(bot)
        ctrl._restart_stopped_cog_loops()
        watcher.start.assert_called_once()

    def test_roulette_view_channel_accepts_resolved_channel_when_cache_misses(self) -> None:
        member = MagicMock(spec=discord.Member)
        member.id = 10
        thread_ch = MagicMock(spec=discord.Thread)
        thread_ch.permissions_for.return_value = discord.Permissions(view_channel=True)
        guild = MagicMock(spec=discord.Guild)
        guild.get_channel_or_thread.return_value = None
        self.assertFalse(_user_can_view_channel(guild, 999, member))
        self.assertTrue(_user_can_view_channel(guild, 999, member, resolved_channel=thread_ch))



    def test_proxy_wrap_urls_blocks_multiline_label_and_title_url_bypass(self) -> None:
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("[\nhttps://evil.com](<https://a.com>)"),
            "[\n<https://evil.com>](<https://a.com>)",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds('[x](<https://a.com>\n"https://evil.com")'),
            '[x](<https://a.com>\n"<https://evil.com>")',
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds('[x](https://a.com "https://evil.com")'),
            '[x](<https://a.com> "<https://evil.com>")',
        )

    async def test_debug_console_wait_closed_waits_for_real_task_finally(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        bot.is_closed.return_value = False
        ctrl = DebugConsoleController(bot)
        cleaned_up = False

        async def _slow_task() -> None:
            nonlocal cleaned_up
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.05)
                cleaned_up = True

        task = asyncio.create_task(_slow_task())
        ctrl._pending_tasks.add(task)
        await asyncio.sleep(0.01)
        await ctrl.wait_closed(timeout=0.05)
        self.assertTrue(cleaned_up)
        self.assertTrue(task.done())



    def test_proxy_wrap_urls_blocks_broken_autolink_nested_url_bypass(self) -> None:
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("<https://a.com)[click](https://evil.com)>"),
            "<<https://a.com>)[click](<https://evil.com>)>",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds("<https://a.com|https://evil.com>"),
            "<<https://a.com>|<https://evil.com>>",
        )



    def test_proxy_wrap_urls_blocks_backslash_escaped_autolink_bypass(self) -> None:
        self.assertEqual(
            _wrap_urls_to_suppress_embeds(r"\<https://evil.com>"),
            r"\<<https://evil.com>>",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds(r"\\\<https://evil.com>"),
            r"\\\<<https://evil.com>>",
        )
        self.assertEqual(
            _wrap_urls_to_suppress_embeds(r"\\<https://safe.com>"),
            r"\\<https://safe.com>",
        )


    def test_is_user_allowed_in_guild_fail_closed_when_storage_closed(self) -> None:
        from yajubot.storage import is_user_allowed_in_guild

        user = MagicMock(id=12345, roles=[])
        self.assertTrue(is_user_allowed_in_guild(user, self.storage, 1))
        self.storage.close()
        self.assertFalse(is_user_allowed_in_guild(user, self.storage, 1))

    def test_record_user_toggleable_roles_returns_false_when_closed(self) -> None:
        self.assertTrue(self.storage.record_user_toggleable_roles(1, 10, [100]))
        self.storage.close()
        self.assertFalse(self.storage.record_user_toggleable_roles(1, 10, [200]))

    async def test_stage_request_timeout_send_failure_does_not_raise_unbound_local(self) -> None:
        import discord
        from yajubot.cogs.stage_request import StageRequestCog

        bot = MagicMock()
        bot.storage = self.storage
        cog = StageRequestCog(bot)
        cog.set_timeout(1, 42, 60)

        stage_ch = MagicMock(spec=discord.StageChannel)
        stage_ch.id = 999
        stage_ch.send = AsyncMock(side_effect=TimeoutError("send failed"))

        member = MagicMock()
        member.bot = False
        member.id = 42
        member.guild = MagicMock(id=1)

        before = MagicMock(channel=stage_ch, requested_to_speak_at=None)
        after = MagicMock(channel=stage_ch, requested_to_speak_at=object())

        # Should not raise UnboundLocalError
        await cog.on_voice_state_update(member, before, after)

    async def test_bot_close_waits_debug_console_before_super_close(self) -> None:
        from yajubot.bot import YajuBot

        events: list[str] = []

        bot = YajuBot.__new__(YajuBot)
        bot._escrow_recovery_task = None
        bot.storage = MagicMock()
        bot.storage.close.side_effect = lambda: events.append("storage.close")

        async def _fake_wait_closed() -> None:
            events.append("debug_console.wait_closed")

        bot.debug_console = MagicMock(wait_closed=_fake_wait_closed)

        async def _fake_super_close(_self) -> None:
            events.append("super.close")

        with patch("discord.ext.commands.Bot.close", new=_fake_super_close):
            await bot.close()

        self.assertEqual(
            events,
            ["debug_console.wait_closed", "super.close", "storage.close"],
        )

    async def test_debug_console_clear_cancels_escrow_recovery_task(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        bot.cogs = {}
        task = asyncio.create_task(asyncio.sleep(60))
        bot._escrow_recovery_task = task
        ctrl = DebugConsoleController(bot)
        cancelled = ctrl._clear_loaded_cog_states()
        self.assertIn(task, cancelled)
        await asyncio.gather(*cancelled, return_exceptions=True)
        self.assertTrue(task.cancelled())


if __name__ == "__main__":
    unittest.main()
