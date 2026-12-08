"""第2回徹底監査で修正した脆弱性・競合・不整合の回帰テスト。"""

from __future__ import annotations

import asyncio
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from yajubot.cogs.poker import PokerTableView
from yajubot.cogs.proxy import REPLY_HEADER_PATTERN, is_reply_header_line
from yajubot.cogs.roles import inspect_self_role
from yajubot.debug_console import DebugConsoleController
from yajubot.poker_engine import PokerTable
from yajubot.ratelimit import _is_retryable_discord_error
from yajubot.storage import ProxyStorage, get_owner_user_id, is_guild_bot_admin
from yajubot.translator import MyMemoryTranslator, TranslationError


class AuditFixesV2Test(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.storage = ProxyStorage(db_path=":memory:")

    def tearDown(self) -> None:
        self.storage.close()

    def test_reply_header_regex_no_redos(self) -> None:
        evil = ":reply1::reply2:@a :[" + ("\\" * 40) + "x"
        t0 = time.perf_counter()
        matched = is_reply_header_line(evil)
        elapsed = time.perf_counter() - t0
        self.assertFalse(matched)
        self.assertLess(elapsed, 0.1)
        valid = ":reply1::reply2:@user :[hello \\[world\\]](https://discord.com/channels/1/2/3)"
        self.assertIsNotNone(REPLY_HEADER_PATTERN.match(valid))

    def test_owner_user_id_dynamic_env_resolution(self) -> None:
        with patch.dict(os.environ, {"BOT_OWNER_USER_ID": "999888777"}):
            self.assertEqual(get_owner_user_id(), 999888777)
            fake_owner = SimpleNamespace(id=999888777, guild_permissions=SimpleNamespace(administrator=False), roles=[])
            self.assertTrue(is_guild_bot_admin(fake_owner, self.storage, 1))

    def test_channel_overwrite_high_risk_blocked_view_channel_warned(self) -> None:
        role_danger = MagicMock(id=10, managed=False, permissions=discord.Permissions.none())
        role_danger.is_default.return_value = False
        role_view_only = MagicMock(id=11, managed=False, permissions=discord.Permissions.none())
        role_view_only.is_default.return_value = False
        ch = SimpleNamespace(
            id=100,
            name="staff-room",
            overwrites={
                role_danger: SimpleNamespace(manage_permissions=True, view_channel=True),
                role_view_only: SimpleNamespace(view_channel=True),
            },
        )
        guild = SimpleNamespace(channels=[ch])

        res_danger = inspect_self_role(role_danger, guild=guild)  # type: ignore[arg-type]
        self.assertTrue(res_danger.is_blocked)

        res_view = inspect_self_role(role_view_only, guild=guild)  # type: ignore[arg-type]
        self.assertFalse(res_view.is_blocked)
        self.assertTrue(res_view.requires_confirmation)

    def test_set_self_assignable_roles_cleans_removed_purchase_prices(self) -> None:
        self.storage.set_self_assignable_roles(1, [100, 200])
        self.storage.set_self_role_purchase_price(1, 100, 500)
        self.storage.set_self_role_purchase_price(1, 200, 800)
        self.assertEqual(self.storage.get_self_role_purchase_prices(1), {100: 500, 200: 800})

        self.storage.set_self_assignable_roles(1, [200])
        self.assertEqual(self.storage.get_self_role_purchase_prices(1), {200: 800})

        self.storage.set_self_assignable_roles(1, [])
        self.assertEqual(self.storage.get_self_role_purchase_prices(1), {})

    def test_try_renew_subscription_billing_requires_existing_row(self) -> None:
        self.storage.set_tadocoin(1, 42, 1000)
        ok, bal = self.storage.try_renew_subscription_billing(1, 42, 999, 200, int(time.time()) + 3600)
        self.assertFalse(ok)
        self.assertEqual(bal, 1000)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 42), 1000)

    def test_atomic_escrow_and_currency_helpers(self) -> None:
        self.storage.set_tadocoin(1, 10, 1000)
        self.storage.set_tadocoin(1, 20, 1000)

        ok1, bal1 = self.storage.try_spend_and_upsert_escrow(1, 10, 400, "g:10", "othello")
        ok2, bal2 = self.storage.try_spend_and_upsert_escrow(1, 20, 400, "g:20", "othello")
        self.assertTrue(ok1 and ok2)
        self.assertEqual(bal1, 600)
        self.assertEqual(bal2, 600)

        self.storage.settle_game_escrows("g:", [(1, 10, 800)])
        self.assertEqual(self.storage.get_tadocoin_balance(1, 10), 1400)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 20), 600)
        self.assertEqual(self.storage.refund_all_game_escrows(), [])

        ok_slot, new_bal = self.storage.try_play_slot_atomic(1, 10, 500, 1500, time.time() + 10)
        self.assertTrue(ok_slot)
        self.assertEqual(new_bal, 2400)

        ok_omi1, bal_omi1 = self.storage.try_draw_omikuji_atomic(1, 10, "2026-12-08", "大吉", 300)
        ok_omi2, bal_omi2 = self.storage.try_draw_omikuji_atomic(1, 10, "2026-12-08", "大吉", 300)
        self.assertTrue(ok_omi1)
        self.assertFalse(ok_omi2)
        self.assertEqual(bal_omi1, 2700)
        self.assertEqual(bal_omi2, 2700)

    async def test_poker_delayed_check_cannot_become_call(self) -> None:
        bot = MagicMock()
        bot.storage = self.storage
        table = PokerTable([1, 2], starting_chips=1000, small_blind=10)
        table.start_hand()
        view = PokerTableView(
            bot,
            guild_id=1,
            host_id=1,
            table=table,
            is_real_tadocoin=False,
        )
        try:
            cp = table.current_player
            assert cp is not None
            initial_seq = view._turn_seq
            view._turn_seq += 1  # 別アクションで手番が1つ進んだ状態を模擬

            inter = MagicMock()
            inter.user = SimpleNamespace(id=cp.user_id)
            inter.message = None
            inter.response = SimpleNamespace(defer=AsyncMock())
            inter.followup = SimpleNamespace(send=AsyncMock())

            await view.handle_player_action(
                inter,
                "check",
                expected_hand=table.hand_number,
                expected_phase=table.phase,
                expected_turn_seq=initial_seq,
            )
            inter.followup.send.assert_awaited_once()
            self.assertIn("キャンセル", inter.followup.send.call_args.args[0])
        finally:
            view.stop()

    def test_debug_console_safe_default_and_confirmation(self) -> None:
        bot = MagicMock()
        ctrl = DebugConsoleController(bot)
        root_items = ctrl.current_items()
        self.assertIn("ステータス", root_items[0].label)
        billing_item = next(i for i in root_items if "強制引き落とし" in i.label)
        self.assertEqual(billing_item.submenu_id, "force_billing_confirm")
        self.assertIsNone(billing_item.action)

    def test_ratelimit_12s_not_clamped_to_10s(self) -> None:
        err = discord.RateLimited(12.5)
        retryable, delay = _is_retryable_discord_error(err)
        self.assertTrue(retryable)
        self.assertAlmostEqual(delay, 12.5)

    async def test_mymemory_non_dict_json_raises_translation_error(self) -> None:
        resp = MagicMock()
        resp.status = 200
        resp.headers = {}
        resp.content = None
        resp.json = AsyncMock(return_value=["not", "a", "dict"])
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.get = MagicMock(return_value=ctx)

        tr = MyMemoryTranslator(lambda: session)
        with self.assertRaises(TranslationError):
            await tr.translate("hello", "en", "ja")


    def test_omikuji_negative_reward_deducts_balance(self) -> None:
        self.storage.set_tadocoin(1, 77, 10000)
        ok, new_bal = self.storage.try_draw_omikuji_atomic(
            1, 77, "2026-12-08", "お　お　は　ず　れ", -5000
        )
        self.assertTrue(ok)
        self.assertEqual(new_bal, 5000)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 77), 5000)

    def test_refund_single_game_escrow_no_double_refund(self) -> None:
        self.storage.set_tadocoin(1, 88, 1000)
        ok, bal = self.storage.try_spend_and_upsert_escrow(1, 88, 300, "p:88", "poker")
        self.assertTrue(ok)
        self.assertEqual(bal, 700)
        b1 = self.storage.refund_single_game_escrow("p:88", 1, 88, 300)
        b2 = self.storage.refund_single_game_escrow("p:88", 1, 88, 300)
        self.assertEqual(b1, 1000)
        self.assertEqual(b2, 1000)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 88), 1000)

    def test_try_spend_and_upsert_escrow_accumulates(self) -> None:
        self.storage.set_tadocoin(1, 89, 1000)
        self.storage.try_spend_and_upsert_escrow(1, 89, 200, "p:89", "poker")
        self.storage.try_spend_and_upsert_escrow(1, 89, 300, "p:89", "poker")
        refunded = self.storage.refund_all_game_escrows()
        self.assertEqual(refunded, [(1, 89, 500, "poker")])
        self.assertEqual(self.storage.get_tadocoin_balance(1, 89), 1000)

    def test_bump_notify_has_aiohttp_imported(self) -> None:
        from yajubot.cogs import bump_notify
        self.assertTrue(hasattr(bump_notify, "aiohttp"))

    def test_manage_events_channel_overwrite_is_blocked(self) -> None:
        role = MagicMock(id=55, managed=False, permissions=discord.Permissions.none())
        role.is_default.return_value = False
        ch = SimpleNamespace(
            id=200,
            name="stage",
            overwrites={role: SimpleNamespace(manage_events=True)},
        )
        guild = SimpleNamespace(channels=[ch])
        res = inspect_self_role(role, guild=guild)  # type: ignore[arg-type]
        self.assertTrue(res.is_blocked)

    def test_check_role_hierarchy_allows_owner_when_bot_check_disabled(self) -> None:
        from yajubot.cogs.admin import _check_role_hierarchy

        bot_top = MagicMock()
        high_role = MagicMock()
        high_role.__ge__ = lambda self, other: True
        guild = SimpleNamespace(owner_id=100, me=SimpleNamespace(top_role=bot_top))
        owner = SimpleNamespace(id=100)
        self.assertIsNotNone(_check_role_hierarchy(guild, owner, high_role, check_bot_hierarchy=True))  # type: ignore[arg-type]
        self.assertIsNone(_check_role_hierarchy(guild, owner, high_role, check_bot_hierarchy=False))  # type: ignore[arg-type]


    def test_replace_game_escrows_by_prefix_and_settle_idempotency(self) -> None:
        self.storage.upsert_game_escrow("poker:aaa:1", 1, 1, 500, "poker")
        self.storage.upsert_game_escrow("poker:aaa:2", 1, 2, 500, "poker")
        self.storage.upsert_game_escrow("poker:bbb:3", 1, 3, 900, "poker")

        self.storage.replace_game_escrows_by_prefix(
            "poker:aaa:",
            [
                ("poker:aaa:1", 1, 1, 700, "poker"),
                ("poker:aaa:2", 1, 2, 300, "poker"),
            ],
        )

        # settle twice: second call must be a no-op (no double payout)
        self.storage.set_tadocoin(1, 1, 0)
        self.storage.set_tadocoin(1, 2, 0)
        self.storage.settle_game_escrows("poker:aaa:", [(1, 1, 700), (1, 2, 300)])
        self.storage.settle_game_escrows("poker:aaa:", [(1, 1, 700), (1, 2, 300)])
        self.assertEqual(self.storage.get_tadocoin_balance(1, 1), 700)
        self.assertEqual(self.storage.get_tadocoin_balance(1, 2), 300)

        # unrelated prefix untouched
        refunded = self.storage.refund_all_game_escrows()
        self.assertEqual(refunded, [(1, 3, 900, "poker")])

    def test_command_tree_interaction_check_skips_error_on_autocomplete(self) -> None:
        from yajubot.bot import YajuCommandTree

        self.storage.set_allow_general_users(1, False)
        client = MagicMock()
        client._connection._command_tree = None
        client.storage = self.storage
        tree = YajuCommandTree(client)

        interaction = MagicMock()
        interaction.guild_id = 1
        interaction.type = discord.InteractionType.autocomplete
        interaction.user = SimpleNamespace(
            id=999999,
            roles=[],
            guild_permissions=SimpleNamespace(administrator=False),
        )
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()
        interaction.response.is_done.return_value = False

        allowed = asyncio.run(tree.interaction_check(interaction))
        self.assertFalse(allowed)
        interaction.response.send_message.assert_not_awaited()

    def test_bump_notify_retry_calls_real_methods(self) -> None:
        import time
        from yajubot.cogs.bump_notify import BumpNotifyCog
        from yajubot.storage import BumpReminderRecord

        self.storage.update_bump_notify_settings(1, bump_enabled=True, channel_id=10)
        rem = self.storage.upsert_bump_reminder(
            1,
            "bump",
            10,
            20,
            time.time() - 1.0,
        )

        bot = MagicMock()
        bot.storage = self.storage
        cog = BumpNotifyCog(bot)
        cog._send_notification = AsyncMock(return_value=False)  # type: ignore[method-assign]
        cog._schedule_task = MagicMock()  # type: ignore[method-assign]

        asyncio.run(cog._run_reminder(rem))
        cog._schedule_task.assert_called_once()
        updated = self.storage.get_bump_reminder(1, "bump")
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertGreater(updated.notify_at, rem.notify_at)

    def test_othello_pvp_btn_uses_atomic_escrow(self) -> None:
        from yajubot.cogs.othello import OthelloModeSelectView

        self.storage.set_tadocoin(1, 55, 1000)
        bot = MagicMock()
        bot.storage = self.storage

        async def _run() -> None:
            view = OthelloModeSelectView(bot, guild_id=1, host_id=55, bet=300)
            interaction = MagicMock()
            interaction.user = SimpleNamespace(id=55)
            interaction.message = MagicMock()
            interaction.response = MagicMock()
            interaction.response.edit_message = AsyncMock()
            await view.pvp_btn.callback(interaction)

        asyncio.run(_run())
        self.assertEqual(self.storage.get_tadocoin_balance(1, 55), 700)
        refunded = self.storage.refund_all_game_escrows()
        self.assertEqual(refunded, [(1, 55, 300, "othello")])
        self.assertEqual(self.storage.get_tadocoin_balance(1, 55), 1000)

if __name__ == "__main__":
    unittest.main()
