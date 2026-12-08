"""第3回徹底監査で修正した通貨・ロール・排他制御・通信エラー整合性の回帰テスト。"""

from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from yajubot.cogs.admin import AdminPanelView, _check_role_hierarchy
from yajubot.cogs.bump_notify import BumpNotifyCog
from yajubot.cogs.othello import OthelloBoardView
from yajubot.cogs.roles import SelfRoleToggleView, _get_role_user_lock
from yajubot.cogs.stage_request import StageRejectTimeoutView, StageRequestView
from yajubot.cogs.tadocoin import (
    TatsuApiError,
    TatsuMigrateConfirmView,
    process_sub_role_billing,
)
from yajubot.config import BotConfig
from yajubot.othello_engine import OthelloGame
from yajubot.storage import ProxyStorage, _SQLITE_INT64_MAX


class AuditFixesV3Test(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.storage = ProxyStorage(db_path=":memory:")

    def tearDown(self) -> None:
        self.storage.close()

    def test_tatsu_migration_int64_clamp_on_huge_points(self) -> None:
        ok, granted, new_bal = self.storage.try_complete_tatsu_migration(
            1, 10, _SQLITE_INT64_MAX, multiplier=15
        )
        self.assertTrue(ok)
        self.assertEqual(granted, _SQLITE_INT64_MAX)
        self.assertEqual(new_bal, _SQLITE_INT64_MAX)
        rec = self.storage.get_tatsu_migration(1, 10)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec[1], _SQLITE_INT64_MAX)

    async def test_tatsu_migration_persistent_transport_error_warns_user(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        bot.config = BotConfig(token="dummy", tatsu_api_key="key")

        view = TatsuMigrateConfirmView(bot, guild_id=1, user_id=42)
        member = MagicMock(spec=discord.Member)
        member.id = 42
        member.roles = []
        member.guild_permissions = SimpleNamespace(administrator=False)

        inter = MagicMock()
        inter.guild = SimpleNamespace(id=1)
        inter.user = member
        inter.response = SimpleNamespace(defer=AsyncMock())
        inter.followup = SimpleNamespace(send=AsyncMock())
        inter.edit_original_response = AsyncMock()

        with (
            patch(
                "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                new=AsyncMock(side_effect=[500, TatsuApiError("down", is_transport_error=True)]),
            ),
            patch(
                "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                new=AsyncMock(side_effect=TatsuApiError("timeout", is_transport_error=True)),
            ),
        ):
            await view.confirm_button.callback(inter)

        inter.followup.send.assert_awaited_once()
        msg = inter.followup.send.call_args.args[0]
        self.assertIn("確認できなかった", msg)
        self.assertFalse(self.storage.has_tatsu_migrated(1, 42))

    def test_try_renew_subscription_billing_optimistic_lock(self) -> None:
        now_ts = int(time.time())
        self.storage.set_tadocoin(1, 7, 1000)
        self.storage.subscribe_user_role(1, 7, 50, now_ts - 10)

        ok1, bal1 = self.storage.try_renew_subscription_billing(
            1, 7, 50, 200, now_ts + 3600, expected_next_billing_ts=now_ts - 10
        )
        self.assertTrue(ok1)
        self.assertEqual(bal1, 800)

        # Stale expected_next_billing_ts must be rejected without charging again
        ok2, bal2 = self.storage.try_renew_subscription_billing(
            1, 7, 50, 200, now_ts + 7200, expected_next_billing_ts=now_ts - 10
        )
        self.assertFalse(ok2)
        self.assertEqual(bal2, 800)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 7), 800)

    async def test_sub_billing_revokes_orphaned_plan_before_due_date(self) -> None:
        future_ts = int(time.time()) + 7 * 24 * 3600
        self.storage.subscribe_user_role(1, 99, 555, future_ts)
        # Plan 555 is NOT in sub_role_plans (deleted)
        self.assertEqual(
            self.storage.get_orphaned_subscriptions(guild_id=1),
            [(1, 99, 555, future_ts)],
        )

        role = MagicMock()
        role.id = 555
        role.name = "OldSub"
        role.managed = False
        role.is_default.return_value = False
        role.permissions = discord.Permissions.none()

        member = MagicMock()
        member.id = 99
        member.roles = [role]
        member.remove_roles = AsyncMock()

        guild = MagicMock()
        guild.id = 1
        guild.name = "G"
        guild.channels = []
        guild.get_role.return_value = role
        guild.fetch_member = AsyncMock(return_value=member)

        bot = MagicMock()
        bot.storage = self.storage
        bot.get_guild.return_value = guild

        renewed, revoked, skipped = await process_sub_role_billing(bot, force=False, guild_id=1)
        self.assertEqual((renewed, revoked, skipped), (0, 1, 0))
        member.remove_roles.assert_awaited_once()
        self.assertEqual(self.storage.get_user_subscriptions(1, 99), {})

    def test_atomic_slot_and_kenja_enforce_db_cooldown(self) -> None:
        now = time.time()
        self.storage.set_tadocoin(1, 15, 2000)

        ok1, bal1 = self.storage.try_play_slot_atomic(
            1, 15, 500, 1000, now + 10.0, now_ts=now
        )
        ok2, bal2 = self.storage.try_play_slot_atomic(
            1, 15, 500, 1000, now + 10.0, now_ts=now + 1.0
        )
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertEqual(bal1, 2500)
        self.assertEqual(bal2, 2500)

        k1 = self.storage.try_enter_kenja_atomic(
            1, 15, "ikisugi", 300, now + 600.0, now_ts=now
        )
        k2 = self.storage.try_enter_kenja_atomic(
            1, 15, "ikisugi", 300, now + 600.0, now_ts=now + 1.0
        )
        self.assertEqual(k1, 2800)
        self.assertEqual(k2, 2800)

    async def test_self_role_toggle_back_blocked_while_lock_held(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        role = MagicMock()
        role.id = 10
        role.name = "Color"
        on_back = AsyncMock()
        view = SelfRoleToggleView(bot, 1, 20, [role], {10}, on_back=on_back)
        try:
            inter = MagicMock()
            inter.user = SimpleNamespace(id=20)
            inter.response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())

            async with _get_role_user_lock(1, 20):
                await view._on_back_click(inter)

            inter.response.defer.assert_awaited_once()
            on_back.assert_not_awaited()
            self.assertFalse(view.is_finished())
        finally:
            view.stop()

    def test_check_role_hierarchy_enforces_hierarchy_for_discord_admin(self) -> None:
        bot_top = MagicMock()
        admin_top = MagicMock()
        target_role = MagicMock()
        target_role.mention = "<@&999>"
        # target_role < bot_top, but target_role >= admin_top
        target_role.__ge__ = lambda self, other: other is admin_top

        guild = SimpleNamespace(owner_id=100, me=SimpleNamespace(top_role=bot_top))
        admin_member = MagicMock(spec=discord.Member)
        admin_member.id = 200
        admin_member.top_role = admin_top
        admin_member.guild_permissions = SimpleNamespace(administrator=True)

        err = _check_role_hierarchy(guild, admin_member, target_role)  # type: ignore[arg-type]
        self.assertIsNotNone(err)

    async def test_admin_panel_concurrent_toggle_is_idempotent(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        panel_a = AdminPanelView(bot, guild_id=1)
        panel_b = AdminPanelView(bot, guild_id=1)
        try:
            owner = MagicMock(spec=discord.Member)
            owner.id = 100
            owner.roles = []
            owner.guild_permissions = discord.Permissions(administrator=True)
            inter_a = MagicMock()
            inter_a.user = owner
            inter_a.response = SimpleNamespace(
                edit_message=AsyncMock(), defer=AsyncMock(), send_message=AsyncMock()
            )
            inter_b = MagicMock()
            inter_b.user = owner
            inter_b.response = SimpleNamespace(
                edit_message=AsyncMock(), defer=AsyncMock(), send_message=AsyncMock()
            )

            # Both panels displayed allow_general_users=True ("クリックで制限")
            await panel_a.toggle_general_users.callback(inter_a)
            await panel_b.toggle_general_users.callback(inter_b)
            self.assertFalse(self.storage.get_guild_settings(1).allow_general_users)

            # Same for toggle_tatsu_migration (both displayed True -> both intend False)
            await panel_a.toggle_tatsu_migration.callback(inter_a)
            await panel_b.toggle_tatsu_migration.callback(inter_b)
            self.assertFalse(self.storage.get_guild_settings(1).tatsu_migration_enabled)
        finally:
            panel_a.stop()
            panel_b.stop()

    async def test_othello_timeout_worker_ignores_stale_turn_seq(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        self.storage.set_tadocoin(1, 10, 500)
        self.storage.set_tadocoin(1, 20, 500)
        self.storage.upsert_game_escrow("othello:t:10", 1, 10, 500, "othello")
        self.storage.upsert_game_escrow("othello:t:20", 1, 20, 500, "othello")

        game = OthelloGame(black_user_id=10, white_user_id=20)
        board = OthelloBoardView(
            bot, 1, game, bet=500, is_practice=False, escrow_prefix="othello:t:"
        )
        try:
            # Simulate player 10 just moved and advanced turn_seq to 1
            board._turn_seq = 1
            await board.on_timeout(expected_seq=0)
            self.assertFalse(board.game.is_aborted)
            self.assertFalse(board._payout_done)
            self.assertEqual(self.storage.get_tadocoin_balance(1, 10), 500)
            self.assertEqual(self.storage.get_tadocoin_balance(1, 20), 500)
        finally:
            board.stop()

    async def test_stage_reject_confirm_defer_failure_does_not_mutate_state(self) -> None:
        cog = MagicMock()
        cog.bot = MagicMock()
        cog.bot.storage = self.storage
        cog.clear_pending = MagicMock()

        rv = StageRequestView(cog, guild_id=1, stage_channel_id=2, requester_id=3, reason="hi")
        reject_view = StageRejectTimeoutView(rv, request_message=None)
        try:
            mod = SimpleNamespace(
                id=99,
                roles=[],
                guild_permissions=SimpleNamespace(administrator=True),
            )
            inter = MagicMock()
            inter.user = mod
            inter.response = SimpleNamespace(
                defer=AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown")),
                send_message=AsyncMock(),
            )
            await reject_view.confirm_reject.callback(inter)
            self.assertFalse(rv._handled)
            self.assertFalse(rv.is_finished())
            cog.clear_pending.assert_not_called()
        finally:
            rv.stop()
            reject_view.stop()

    async def test_bump_notify_forbidden_stops_retrying(self) -> None:
        self.storage.update_bump_notify_settings(1, bump_enabled=True, channel_id=10)
        rem = self.storage.upsert_bump_reminder(1, "bump", 10, 20, time.time() - 1.0)

        ch_forbidden = MagicMock()
        ch_forbidden.send = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "missing permissions")
        )
        bot = MagicMock()
        bot.storage = self.storage
        bot.get_channel.return_value = ch_forbidden
        cog = BumpNotifyCog(bot)

        # Permanent Forbidden -> returns True (do NOT loop every 60s forever)
        done = await cog._send_notification(rem)
        self.assertTrue(done)

        # Transient TimeoutError -> returns False (allow 60s retry)
        ch_timeout = MagicMock()
        ch_timeout.send = AsyncMock(side_effect=TimeoutError("timed out"))
        bot.get_channel.return_value = ch_timeout
        with patch("yajubot.ratelimit.asyncio.sleep", new=AsyncMock()):
            done_transient = await cog._send_notification(rem)
        self.assertFalse(done_transient)


    def test_restore_role_toggle_backup_restores_purchase_prices(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            backup_path = Path(td) / "role_backup.json"
            st = ProxyStorage(db_path, role_backup_path=backup_path)
            try:
                st.set_self_assignable_roles(1, [101, 102])
                st.set_self_role_purchase_price(1, 101, 2500)
                st.record_user_toggleable_roles(1, 5, [101])
                # Clear DB rows (simulating DB wipe/reset while backup JSON exists)
                with st._lock:
                    with st._immediate_tx_locked():
                        st._conn.execute("DELETE FROM guild_settings")
                        st._conn.execute("DELETE FROM self_role_purchase_prices")
                        st._conn.execute("DELETE FROM user_toggleable_roles")
                    st._guild_settings_cache.clear()
                st.restore_role_toggle_backup(1)
                self.assertEqual(st.get_self_role_purchase_prices(1), {101: 2500})
            finally:
                st.close()

    def test_atomic_slot_status_and_kenja_checked_distinguish_cooldown(self) -> None:
        now = time.time()
        self.storage.set_tadocoin(1, 30, 1000)

        st1, bal1 = self.storage.try_play_slot_atomic_status(1, 30, 500, 0, now + 10.0, now_ts=now)
        self.assertEqual((st1, bal1), ("ok", 500))
        st2, bal2 = self.storage.try_play_slot_atomic_status(1, 30, 500, 0, now + 10.0, now_ts=now + 1.0)
        self.assertEqual((st2, bal2), ("cooldown", 500))
        st3, bal3 = self.storage.try_play_slot_atomic_status(1, 30, 900, 0, now + 30.0, now_ts=now + 20.0)
        self.assertEqual((st3, bal3), ("insufficient", 500))

        ok1, kb1 = self.storage.try_enter_kenja_atomic_checked(1, 30, "chinpokodance", 200, now + 600.0, now_ts=now)
        ok2, kb2 = self.storage.try_enter_kenja_atomic_checked(1, 30, "chinpokodance", 200, now + 600.0, now_ts=now + 1.0)
        self.assertEqual((ok1, kb1), (True, 700))
        self.assertEqual((ok2, kb2), (False, 700))

    def test_ratelimit_rejects_retry_after_exceeding_max_wait(self) -> None:
        from yajubot.ratelimit import _is_retryable_discord_error

        err = discord.RateLimited(10.0)
        retryable, delay = _is_retryable_discord_error(err, max_wait=5.0)
        self.assertFalse(retryable)
        self.assertAlmostEqual(delay, 10.0)

    def test_proxy_trailing_backslash_reply_header_matches_pattern(self) -> None:
        from yajubot.cogs.proxy import REPLY_HEADER_PATTERN, format_reply_header

        msg = MagicMock()
        msg.author = SimpleNamespace(display_name="tester", bot=False, id=1)
        msg.webhook_id = None
        msg.content = "abc\\"
        msg.jump_url = "https://discord.com/channels/1/2/3"
        msg.attachments = []
        hdr = format_reply_header(msg)
        self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))

    def test_roulette_supports_voice_and_stage_channels(self) -> None:
        from yajubot.cogs.roulette import _ROULETTE_MESSAGEABLE_CHANNEL_TYPES

        self.assertIn(discord.VoiceChannel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES)
        self.assertIn(discord.StageChannel, _ROULETTE_MESSAGEABLE_CHANNEL_TYPES)

    def test_shinkei_multiplayer_forfeit_to_solo_activates_time_limit(self) -> None:
        from yajubot.cogs.shinkei import DIFFICULTIES, ShinkeiGame

        game = ShinkeiGame(
            guild_id=1,
            host_id=10,
            difficulty=DIFFICULTIES["super_ikisugi"],
            cards=[],
            players=[10, 20],
            started_as_multiplayer=True,
        )
        self.assertTrue(game.has_time_limit)
        orig_started = game.started_at
        outcome = game.forfeit_player(20)
        self.assertEqual(outcome, "forfeited")
        self.assertEqual(game.players, [10])
        self.assertTrue(game.has_time_limit)
        self.assertEqual(game.started_at, orig_started)

    async def test_tadocoin_chat_reward_excludes_thread_under_excluded_category(self) -> None:
        from yajubot.cogs.tadocoin import TadocoinCog

        self.storage.set_tadocoin_excluded_channels(1, [900])
        bot = MagicMock()
        bot.storage = self.storage
        bot.user = None
        cog = TadocoinCog(bot)

        msg = MagicMock()
        msg.author = SimpleNamespace(
            id=50,
            bot=False,
            roles=[],
            guild_permissions=SimpleNamespace(administrator=False),
        )
        msg.guild = SimpleNamespace(id=1)
        msg.mentions = []
        msg.channel = SimpleNamespace(id=999, parent_id=950, category_id=900)

        await cog.on_message(msg)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 50), 0)

    async def test_onetime_shop_rejects_stale_price_without_charging(self) -> None:
        from yajubot.cogs.roles import OneTimeRoleShopView

        self.storage.set_self_assignable_roles(1, [77])
        self.storage.set_self_role_purchase_price(1, 77, 50000)
        self.storage.set_tadocoin(1, 42, 100000)

        role = MagicMock()
        role.id = 77
        role.name = "VIP"
        role.mention = "<@&77>"
        role.position = 1
        role.managed = False
        role.is_default.return_value = False
        role.permissions = discord.Permissions.none()

        member = MagicMock(spec=discord.Member)
        member.id = 42
        member.roles = []

        guild = MagicMock()
        guild.id = 1
        guild.channels = []
        guild.me = SimpleNamespace(id=1, top_role=MagicMock())
        guild.get_role.return_value = role
        guild.fetch_member = AsyncMock(return_value=member)

        bot = MagicMock()
        bot.storage = self.storage

        view = OneTimeRoleShopView(bot, 1, 42, [(role, 1000, False)])
        try:
            inter = MagicMock()
            inter.guild = guild
            inter.user = member
            inter.data = {"values": ["77:1000"]}
            inter.response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
            inter.followup = SimpleNamespace(send=AsyncMock())
            inter.edit_original_response = AsyncMock()

            await view._on_select(inter)
            self.assertEqual(self.storage.get_tadocoin_balance(1, 42), 100000)
            inter.followup.send.assert_awaited()
            self.assertIn("価格が変更", inter.followup.send.call_args.args[0])
        finally:
            view.stop()

    async def test_bump_notify_stops_retrying_after_max_age(self) -> None:
        self.storage.update_bump_notify_settings(1, bump_enabled=True, channel_id=10)
        old_created = time.time() - (120 * 60 + 4000)
        rem = self.storage.upsert_bump_reminder(
            1, "bump", 10, 20, time.time() - 1.0, created_at=old_created
        )
        bot = MagicMock()
        bot.storage = self.storage
        cog = BumpNotifyCog(bot)
        cog._send_notification = AsyncMock(return_value=False)  # type: ignore[method-assign]
        cog._schedule_task = MagicMock()  # type: ignore[method-assign]

        await cog._run_reminder(rem)
        cog._schedule_task.assert_not_called()
        self.assertIsNone(self.storage.get_bump_reminder(1, "bump"))

    async def test_sub_billing_does_not_revoke_on_conflict_or_closed(self) -> None:
        now_ts = int(time.time())
        self.storage.set_tadocoin(1, 77, 10000)
        self.storage.set_sub_role_plan(1, 80, 500)
        self.storage.subscribe_user_role(1, 77, 80, now_ts - 10)

        # Conflict case: stale expected_next_billing_ts returns ("conflict", 10000)
        st, bal = self.storage.try_renew_subscription_billing_status(
            1, 77, 80, 500, now_ts + 3600, expected_next_billing_ts=now_ts - 999
        )
        self.assertEqual((st, bal), ("conflict", 10000))

        # Mock storage returning ("conflict", 10000) must NOT remove role or unsubscribe
        role = MagicMock()
        role.id = 80
        role.name = "SubRole"
        role.managed = False
        role.is_default.return_value = False
        role.permissions = discord.Permissions.none()

        member = MagicMock()
        member.id = 77
        member.roles = [role]
        member.remove_roles = AsyncMock()

        guild = MagicMock()
        guild.id = 1
        guild.name = "G"
        guild.channels = []
        guild.get_role.return_value = role
        guild.fetch_member = AsyncMock(return_value=member)

        bot = MagicMock()
        bot.storage = self.storage
        bot.get_guild.return_value = guild

        with patch.object(
            self.storage,
            "try_renew_subscription_billing_status",
            return_value=("conflict", 10000),
        ):
            renewed, revoked, skipped = await process_sub_role_billing(bot, force=False, guild_id=1)
        self.assertEqual((renewed, revoked, skipped), (0, 0, 1))
        member.remove_roles.assert_not_awaited()
        self.assertIn(80, self.storage.get_user_subscriptions(1, 77))

    def test_translate_reply_header_escapes_trailing_backslash(self) -> None:
        from yajubot.cogs.proxy import REPLY_HEADER_PATTERN
        from yajubot.cogs.translate import TranslateCog

        cog = TranslateCog(MagicMock())
        src_msg = MagicMock()
        src_msg.jump_url = "https://discord.com/channels/1/2/3"
        src_msg.attachments = []
        src_msg.embeds = []
        hdr = cog._build_reply_header("<@1>", "hello\\", source_message=src_msg)
        self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))

    def test_try_renew_subscription_checks_row_before_balance(self) -> None:
        # Missing subscription row with 0 balance must return "conflict", NOT "insufficient"
        st, bal = self.storage.try_renew_subscription_billing_status(
            1, 999, 888, 500, int(time.time()) + 3600, expected_next_billing_ts=12345
        )
        self.assertEqual((st, bal), ("conflict", 0))

    def test_binjou_has_aiohttp_imported(self) -> None:
        from yajubot.cogs import binjou

        self.assertTrue(hasattr(binjou, "aiohttp"))


    def test_binjou_settings_embed_displays_inverted_mode(self) -> None:
        from yajubot.cogs.admin import build_binjou_settings_embed

        settings = self.storage.set_binjou_channels_inverted(1, True)
        embed = build_binjou_settings_embed(settings)
        field_map = {f.name: f.value for f in embed.fields}
        self.assertIn("反転モード", field_map)
        self.assertIn("ON", field_map["反転モード"])

    def test_purchased_role_converted_to_sub_remains_eligible_for_buyer(self) -> None:
        from yajubot.cogs.roles import resolve_user_eligible_roles

        # User bought role 500 as one-time, then admin converted role 500 to sub plan
        self.storage.record_user_purchased_role(1, 42, 500, price_paid=3000)
        self.storage.set_sub_role_plan(1, 500, 100)

        role = MagicMock(spec=discord.Role)
        role.id = 500
        role.name = "VIP"
        role.position = 5
        role.managed = False
        role.is_default.return_value = False
        role.permissions = discord.Permissions.none()

        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.default_role = MagicMock(id=0)
        guild.get_role.side_effect = lambda rid: role if rid == 500 else None

        buyer = MagicMock(spec=discord.Member)
        buyer.id = 42
        buyer.roles = []

        non_buyer = MagicMock(spec=discord.Member)
        non_buyer.id = 43
        non_buyer.roles = []

        eligible_buyer, _ = resolve_user_eligible_roles(self.storage, guild, buyer)
        eligible_non_buyer, _ = resolve_user_eligible_roles(self.storage, guild, non_buyer)
        self.assertEqual([r.id for r in eligible_buyer], [500])
        self.assertEqual(eligible_non_buyer, [])


    def test_strip_invisible_meta_handles_nested_sequences(self) -> None:
        from yajubot.cogs.proxy import ZW_0, ZW_1, ZW_WRAP, encode_proxy_author_id, strip_invisible_meta

        inner = f"{ZW_WRAP}{ZW_0}{ZW_WRAP}"
        nested = f"{ZW_WRAP}{inner}{ZW_1}{ZW_0}{ZW_1}{ZW_WRAP}hello"
        self.assertEqual(strip_invisible_meta(nested), "hello")
        encoded = encode_proxy_author_id(12345)
        self.assertEqual(strip_invisible_meta(f"hi{encoded}"), "hi")

    def test_poker_short_all_in_does_not_reopen_raise_for_acted_player(self) -> None:
        from yajubot.poker_engine import PokerTable

        table = PokerTable(player_ids=[1, 2, 3], starting_chips=1000, small_blind=10)
        table.start_hand()
        table.phase = "FLOP"
        table.current_bet = 100
        table.min_raise_increment = 100
        for p in table.players:
            p.folded = False
            p.all_in = False
            p.chips = 900
            p.street_bet = 100
            p.acted_this_street = True
        table.players[2].chips = 20
        table.players[2].acted_this_street = False
        table.current_turn_idx = 2
        table.apply_action(table.players[2].user_id, "all_in")
        legal = table.get_legal_actions(table.players[0].user_id)
        self.assertIsNotNone(legal)
        assert legal is not None
        self.assertFalse(legal.can_bet_or_raise)

    def test_ratelimit_ignores_nan_retry_after(self) -> None:
        from yajubot.ratelimit import _is_retryable_discord_error, extract_retry_after

        err = discord.RateLimited(float("nan"))
        self.assertIsNone(extract_retry_after(err))
        retryable, delay = _is_retryable_discord_error(err)
        self.assertTrue(retryable)
        self.assertEqual(delay, 1.0)


    def test_omikuji_rejects_earlier_date_after_midnight_draw(self) -> None:
        ok1, _ = self.storage.try_draw_omikuji_atomic(1, 50, "2026-12-09", "大吉", 1000)
        ok2, _ = self.storage.try_draw_omikuji_atomic(1, 50, "2026-12-08", "大吉", 1000)
        self.assertTrue(ok1)
        self.assertFalse(ok2)

    async def test_admin_panel_lookup_does_not_lock_menu_select(self) -> None:
        from yajubot.cogs.admin import AdminPanelView

        bot = MagicMock()
        bot.storage = self.storage
        view = AdminPanelView(bot, guild_id=1)
        try:
            admin_user = MagicMock(spec=discord.Member)
            admin_user.id = 10
            admin_user.roles = []
            admin_user.guild_permissions = discord.Permissions(administrator=True)

            inter = MagicMock(spec=discord.Interaction)
            inter.user = admin_user
            inter.response = MagicMock()
            inter.response.send_modal = AsyncMock()
            inter.response.defer = AsyncMock()
            inter.response.edit_message = AsyncMock()

            view.menu_select._values = ["lookup"]
            await view.menu_select.callback(inter)
            inter.response.send_modal.assert_awaited_once()
            self.assertFalse(getattr(view, "_transitioning", False))
        finally:
            view.stop()

    def test_storage_empty_escrow_prefix_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.storage.delete_game_escrows_by_prefix("")
        with self.assertRaises(ValueError):
            self.storage.replace_game_escrows_by_prefix("", [])
        with self.assertRaises(ValueError):
            self.storage.settle_game_escrows("", [])


    def test_stage_request_timeout_persists_in_storage(self) -> None:
        from yajubot.cogs.stage_request import StageRequestCog

        bot = MagicMock()
        bot.storage = self.storage
        cog1 = StageRequestCog(bot)
        cog1.set_timeout(1, 77, 3600)
        self.assertIsNotNone(cog1.get_timeout_until(1, 77))

        # New Cog instance (simulating restart) still sees timeout from storage
        cog2 = StageRequestCog(bot)
        self.assertIsNotNone(cog2.get_timeout_until(1, 77))

    def test_refund_single_game_escrow_does_not_delete_on_non_positive_amount(self) -> None:
        self.storage.set_tadocoin(1, 90, 1000)
        ok, bal = self.storage.try_spend_and_upsert_escrow(1, 90, 400, "test:1:90", "poker")
        self.assertTrue(ok)
        self.assertEqual(bal, 600)
        self.storage.refund_single_game_escrow("test:1:90", 1, 90, 0)
        # Escrow must still exist and be refundable
        refunded = self.storage.refund_all_game_escrows()
        self.assertEqual(len(refunded), 1)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 90), 1000)


    def test_parse_message_id_rejects_int64_overflow(self) -> None:
        from yajubot.cogs.admin import parse_message_id

        self.assertEqual(parse_message_id("123456789012345678"), 123456789012345678)
        self.assertIsNone(parse_message_id("99999999999999999999999"))
        self.assertIsNone(parse_message_id("https://discord.com/channels/1/2/99999999999999999999999"))

    def test_record_proxy_message_keyword_name_matches_storage(self) -> None:
        self.storage.record_proxy_message(
            proxy_msg_id=777001,
            guild_id=1,
            channel_id=2,
            author_id=3,
            content="legacy",
        )
        rec = self.storage.get_proxy_message(777001)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.author_id, 3)

    def test_refund_single_game_escrow_partial_decrement(self) -> None:
        self.storage.add_tadocoin(1, 91, 1000)
        ok, _ = self.storage.try_spend_and_upsert_escrow(1, 91, 300, "acc:1:91", "test")
        self.assertTrue(ok)
        ok, _ = self.storage.try_spend_and_upsert_escrow(1, 91, 200, "acc:1:91", "test")
        self.assertTrue(ok)
        # Accumulated escrow is 500; refunding 200 should leave 300 in escrow
        bal = self.storage.refund_single_game_escrow("acc:1:91", 1, 91, 200)
        self.assertEqual(bal, 700)
        refunded = self.storage.refund_all_game_escrows()
        self.assertEqual(len(refunded), 1)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 91), 1000)

    def test_resolve_reply_target_with_reply_to_and_permissions(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        import discord
        from yajubot.cogs.proxy import ProxyCog, ProxyError

        bot = MagicMock()
        bot.storage = self.storage
        cog = ProxyCog(bot)

        fake_msg = MagicMock()
        fake_msg.id = 555666

        async def run() -> None:
            member_no_perm = MagicMock(spec=discord.Member)
            member_no_perm.id = 10
            channel = MagicMock()
            channel.id = 20
            perms_no = MagicMock(read_message_history=False)
            channel.permissions_for = MagicMock(return_value=perms_no)
            channel.fetch_message = AsyncMock(return_value=fake_msg)

            with self.assertRaises(ProxyError):
                await cog.resolve_reply_target(
                    channel=channel,
                    user_id=10,
                    user=member_no_perm,
                    reply_to="555666",
                )

            perms_yes = MagicMock(read_message_history=True)
            channel.permissions_for = MagicMock(return_value=perms_yes)
            msg, _, _, _ = await cog.resolve_reply_target(
                channel=channel,
                user_id=10,
                user=member_no_perm,
                reply_to="555666",
            )
            self.assertIs(msg, fake_msg)

        asyncio.run(run())

    def test_roulette_elimination_on_timeout_runs_after_stop(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        from yajubot.cogs.roulette import RouletteEliminationStepView

        async def run() -> None:
            cog = MagicMock()
            cog._active_elim_views = set()
            cog.bot.storage.get_roulette = MagicMock(return_value=MagicMock(status="running_elimination"))
            lock = asyncio.Lock()
            cog._get_roulette_lock = MagicMock(return_value=lock)
            cog._close_and_delete_roulette_locked = AsyncMock()
            roulette = MagicMock(id=42)
            cands = [MagicMock(id=1, text="A", user_id=1), MagicMock(id=2, text="B", user_id=2)]

            view = RouletteEliminationStepView(cog, roulette, cands, step_count=1)
            view._message = MagicMock()
            view._message.edit = AsyncMock()
            # Simulate discord.py 2.7.1 _dispatch_timeout setting stopped before on_timeout
            view.stop()
            self.assertTrue(view.is_finished())

            await view.on_timeout()
            cog._close_and_delete_roulette_locked.assert_awaited_once_with(42)
            view._message.edit.assert_awaited_once_with(view=None)

            # Second call must be idempotent
            await view.on_timeout()
            cog._close_and_delete_roulette_locked.assert_awaited_once_with(42)

        asyncio.run(run())

    def test_vc_camera_guard_warning_cooldown(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        from yajubot.cogs.vc_camera_guard import VcCameraGuardCog

        async def run() -> None:
            bot = MagicMock()
            cog = VcCameraGuardCog(bot)

            vc = MagicMock()
            vc.send = AsyncMock()
            member = MagicMock()
            member.bot = False
            member.id = 100
            member.guild = MagicMock(id=200)
            member.mention = "<@100>"
            member.voice = MagicMock(self_video=True)
            member.move_to = AsyncMock()

            before = MagicMock(self_video=False, channel=vc)
            after = MagicMock(self_video=True, channel=vc)

            await cog.on_voice_state_update(member, before, after)
            await cog.on_voice_state_update(member, before, after)
            # Disconnect runs twice, warning only sent once due to cooldown
            self.assertEqual(member.move_to.await_count, 2)
            self.assertEqual(vc.send.await_count, 1)

        asyncio.run(run())

    def test_admin_panel_menu_select_resets_transitioning_on_db_error(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        from yajubot.cogs.admin import AdminPanelView

        async def run() -> None:
            bot = MagicMock()
            bot.storage = MagicMock()
            bot.storage.get_guild_settings = MagicMock(return_value=MagicMock())
            bot.storage.get_bump_notify_settings = MagicMock(side_effect=RuntimeError("db fail"))

            view = AdminPanelView(bot, guild_id=999)
            import discord
            interaction = MagicMock()
            interaction.user = MagicMock(spec=discord.Member)
            interaction.user.id = 12345
            interaction.user.roles = []
            interaction.user.guild = MagicMock(id=999)
            interaction.user.guild_permissions = discord.Permissions(administrator=True)
            interaction.response = MagicMock()
            view.menu_select._values = ["bump_notify"]

            with self.assertRaises(RuntimeError):
                await view.menu_select.callback(interaction)
            self.assertFalse(view._transitioning)
            view.stop()

        asyncio.run(run())

    def test_complete_one_time_role_purchase_is_atomic(self) -> None:
        self.storage.add_tadocoin(1, 55, 1000)
        self.storage.set_sub_role_plan(1, 500, 100)
        self.storage.subscribe_user_role(1, 55, 500, 9999999999)
        ok, _ = self.storage.try_spend_and_upsert_escrow(1, 55, 400, "rolebuy:1:55:500", "role_purchase")
        self.assertTrue(ok)

        self.storage.complete_one_time_role_purchase(
            1, 55, 500, price_paid=400, unsubscribe_sub=True, escrow_id="rolebuy:1:55:500"
        )
        self.assertIn(500, self.storage.get_user_purchased_roles(1, 55))
        self.assertNotIn(500, self.storage.get_user_subscriptions(1, 55))
        # Escrow must be gone so restart refund yields nothing
        self.assertEqual(self.storage.refund_all_game_escrows(), [])
        self.assertEqual(self.storage.get_tadocoin_balance(1, 55), 600)

    def test_post_launcher_stops_per_message_view(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        from yajubot.cogs.proxy import ProxyCog

        bot = MagicMock()
        bot.storage = self.storage
        cog = ProxyCog(bot)

        sent_views = []

        async def fake_send(*, embed=None, view=None):
            sent_views.append(view)
            m = MagicMock()
            m.id = 888999
            return m

        channel = MagicMock()
        channel.id = 777
        channel.send = AsyncMock(side_effect=fake_send)

        async def run() -> None:
            await cog.post_launcher(channel)
            self.assertEqual(len(sent_views), 1)
            self.assertTrue(sent_views[0].is_finished())

        asyncio.run(run())

    def test_roulette_elim_on_timeout_skips_recovered_roulette(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        from yajubot.cogs.roulette import RouletteEliminationStepView

        async def run() -> None:
            cog = MagicMock()
            cog._active_elim_views = set()
            cog._get_roulette_lock = MagicMock(return_value=asyncio.Lock())
            cog._close_and_delete_roulette_locked = AsyncMock()
            cog.bot = MagicMock()
            cog.bot.storage = MagicMock()
            cog.bot.storage.get_roulette = MagicMock(return_value=MagicMock(status="waiting_start"))
            roulette = MagicMock(id=99)
            cands = [MagicMock(id=1, text="A", user_id=1), MagicMock(id=2, text="B", user_id=2)]

            view = RouletteEliminationStepView(cog, roulette, cands, step_count=1)
            view.stop()
            await view.on_timeout()
            cog._close_and_delete_roulette_locked.assert_not_awaited()

        asyncio.run(run())

    def test_build_self_role_warning_embed_respects_6000_char_limit(self) -> None:
        from unittest.mock import MagicMock
        from yajubot.cogs.admin import build_self_role_warning_embed

        warning_roles = []
        for i in range(10):
            r = MagicMock()
            r.name = f"SuperRole_{i}_" + ("X" * 80)
            r.mention = f"<@&{1000 + i}>"
            perms = [f"チャンネル上書き権限テスト_{j}_" + ("Y" * 80) for j in range(12)]
            warning_roles.append((r, perms))
        embed = build_self_role_warning_embed(warning_roles)
        self.assertLessEqual(len(embed), 6000)

    def test_stage_request_rejects_without_request_to_speak_perm(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        import discord
        from yajubot.cogs.stage_request import StageRequestCog

        bot = MagicMock()
        bot.storage = self.storage
        cog = StageRequestCog(bot)

        async def run() -> None:
            channel = MagicMock(spec=discord.StageChannel)
            channel.id = 300
            channel.permissions_for = MagicMock(return_value=MagicMock(request_to_speak=False))
            member = MagicMock(spec=discord.Member)
            member.id = 400
            member.voice = MagicMock(channel=channel, suppress=True)
            guild = MagicMock()
            guild.id = 100
            guild.get_member = MagicMock(return_value=member)
            interaction = MagicMock()
            interaction.guild = guild
            interaction.channel = channel
            interaction.user = member
            interaction.response = MagicMock()
            interaction.response.send_message = AsyncMock()

            await cog.speaker_request.callback(cog, interaction)
            interaction.response.send_message.assert_awaited_once()
            self.assertIn("権限がない", interaction.response.send_message.call_args.args[0])

        asyncio.run(run())

    def test_proxy_repost_launcher_failure_sets_backoff(self) -> None:
        import time
        from unittest.mock import AsyncMock, MagicMock
        import discord
        from yajubot.cogs.proxy import ProxyCog, LAUNCHER_THROTTLE_SECONDS

        bot = MagicMock()
        bot.storage = self.storage
        cog = ProxyCog(bot)
        cog._latest_launcher_ids[555] = 111
        cog._delete_previous_launcher = AsyncMock()
        cog.post_launcher = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "missing perms")
        )

        channel = MagicMock()
        channel.id = 555

        async def run() -> None:
            before = time.monotonic()
            with self.assertRaises(discord.Forbidden):
                await cog._repost_launcher_now(channel)
            recorded = cog._last_launcher_repost_time.get(555, 0.0)
            # Backoff should push next eligible repost ~60s into the future
            self.assertGreaterEqual(recorded - before, 50.0)
            wait_sec = LAUNCHER_THROTTLE_SECONDS - (time.monotonic() - recorded)
            self.assertGreater(wait_sec, 50.0)

        asyncio.run(run())

    def test_stage_voice_state_ignores_speaker_invite_and_allow_button_checks_perm(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock, MagicMock
        import discord
        from yajubot.cogs.stage_request import StageRequestCog, StageHandRaisePromptView

        bot = MagicMock()
        bot.storage = self.storage
        cog = StageRequestCog(bot)

        async def run() -> None:
            stage = MagicMock(spec=discord.StageChannel)
            stage.id = 900
            stage.send = AsyncMock()
            stage.permissions_for = MagicMock(return_value=MagicMock(request_to_speak=False))

            member = MagicMock(spec=discord.Member)
            member.bot = False
            member.id = 42
            member.guild = MagicMock(id=77)
            member.voice = MagicMock(channel=stage, suppress=True)

            # 1) Speaker invite (after.suppress=False) must NOT send hand-raise prompt
            before = MagicMock(requested_to_speak_at=None, channel=stage, suppress=True)
            after = MagicMock(
                requested_to_speak_at=datetime.now(timezone.utc),
                channel=stage,
                suppress=False,
            )
            await cog.on_voice_state_update(member, before, after)
            stage.send.assert_not_awaited()

            # 2) allow_button must reject when request_to_speak permission is missing
            bot.get_channel = MagicMock(return_value=stage)
            view = StageHandRaisePromptView(cog, guild_id=77, stage_channel_id=900, requester_id=42)
            inter = MagicMock()
            inter.guild = MagicMock(id=77)
            inter.guild.get_member = MagicMock(return_value=member)
            inter.user = member
            inter.response = MagicMock()
            inter.response.send_message = AsyncMock()

            await view.allow_button.callback(inter)
            inter.response.send_message.assert_awaited_once()
            self.assertIn("権限がない", inter.response.send_message.call_args.args[0])
            self.assertTrue(view.is_finished())

        asyncio.run(run())

if __name__ == "__main__":
    unittest.main()
