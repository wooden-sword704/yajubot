"""統合 /role コマンド・買い切りロール・データバックアップの単体テスト。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from yajubot.bot import YajuBot
from yajubot.cogs.admin import (
    SelfRolePriceModal,
    SelfRolePurchaseSettingView,
    SelfRoleSettingView,
)
from yajubot.cogs.roles import (
    OneTimeRoleShopView,
    RoleMenuView,
    RolesCog,
    SelfRoleToggleView,
    resolve_one_time_shop_roles,
    resolve_user_eligible_roles,
)
from yajubot.cogs.tadocoin import SubRoleView, TadocoinCog
from yajubot.config import BotConfig
from yajubot.storage import OWNER_USER_ID, ProxyStorage


def _make_role(
    role_id: int,
    name: str,
    permissions: discord.Permissions | None = None,
    *,
    position: int = 1,
) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.mention = f"<@&{role_id}>"
    role.permissions = permissions or discord.Permissions.none()
    role.is_default.return_value = False
    role.managed = False
    role.position = position
    role.__ge__ = lambda self, other: self.position >= getattr(other, "position", 0)
    role.__lt__ = lambda self, other: self.position < getattr(other, "position", 0)
    return role


def _make_guild_and_member(
    guild_id: int,
    user_id: int,
    roles_map: dict[int, MagicMock],
    *,
    bot_top_pos: int = 100,
) -> tuple[MagicMock, MagicMock]:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = []
    member.add_roles = AsyncMock(
        side_effect=lambda *rs, **kw: [
            member.roles.append(r) for r in rs if r not in member.roles
        ]
    )
    member.remove_roles = AsyncMock(
        side_effect=lambda *rs, **kw: [
            member.roles.remove(r) for r in rs if r in member.roles
        ]
    )

    bot_top = _make_role(999, "BotTop", position=bot_top_pos)
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "TestGuild"
    guild.owner_id = OWNER_USER_ID
    guild.me = SimpleNamespace(top_role=bot_top)
    guild.get_role.side_effect = lambda rid: roles_map.get(rid)
    guild.get_member.side_effect = lambda uid: member if uid == user_id else None
    guild.fetch_member = AsyncMock(return_value=member)
    return guild, member


class UnifiedRoleAndOneTimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_commands_merged_into_role_and_menu_navigation(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            roles_cog = RolesCog(bot)
            tadocoin_cog = TadocoinCog(bot)
            await bot.add_cog(roles_cog)
            await bot.add_cog(tadocoin_cog)

            cmd_names = {c.name for c in bot.tree.get_commands()}
            self.assertIn("role", cmd_names)
            self.assertNotIn("subrole", cmd_names)

            guild_id = 100
            r_toggle = _make_role(10, "付け外し", position=2)
            r_shop = _make_role(20, "買い切り", position=3)
            r_sub = _make_role(30, "サブスク", position=4)
            guild, member = _make_guild_and_member(
                guild_id, 42, {10: r_toggle, 20: r_shop, 30: r_sub}
            )
            member.roles = [r_toggle]

            bot.storage.set_self_assignable_roles(guild_id, [10, 20])
            bot.storage.set_self_role_purchase_price(guild_id, 20, 500)
            bot.storage.set_sub_role_plan(guild_id, 30, 300)

            # /role opens RoleMenuView
            inter = MagicMock(spec=discord.Interaction)
            inter.guild = guild
            inter.user = member
            inter.response = MagicMock()
            inter.response.send_message = AsyncMock()
            await roles_cog.role_panel.callback(roles_cog, inter)

            menu_view = inter.response.send_message.call_args.kwargs["view"]
            self.assertIsInstance(menu_view, RoleMenuView)

            # Navigate to toggle menu and back
            inter_btn1 = MagicMock(spec=discord.Interaction)
            inter_btn1.guild = guild
            inter_btn1.user = member
            inter_btn1.response = MagicMock()
            inter_btn1.response.edit_message = AsyncMock()
            await menu_view.toggle_menu_button.callback(inter_btn1)
            toggle_view = inter_btn1.response.edit_message.call_args.kwargs["view"]
            self.assertIsInstance(toggle_view, SelfRoleToggleView)

            inter_back1 = MagicMock(spec=discord.Interaction)
            inter_back1.guild = guild
            inter_back1.user = member
            inter_back1.response = MagicMock()
            inter_back1.response.edit_message = AsyncMock()
            await toggle_view._on_back_click(inter_back1)
            self.assertIsInstance(
                inter_back1.response.edit_message.call_args.kwargs["view"],
                RoleMenuView,
            )

            # Navigate to one-time shop menu and back
            inter_btn2 = MagicMock(spec=discord.Interaction)
            inter_btn2.guild = guild
            inter_btn2.user = member
            inter_btn2.response = MagicMock()
            inter_btn2.response.edit_message = AsyncMock()
            await menu_view.shop_menu_button.callback(inter_btn2)
            shop_view = inter_btn2.response.edit_message.call_args.kwargs["view"]
            self.assertIsInstance(shop_view, OneTimeRoleShopView)

            inter_back2 = MagicMock(spec=discord.Interaction)
            inter_back2.guild = guild
            inter_back2.user = member
            inter_back2.response = MagicMock()
            inter_back2.response.edit_message = AsyncMock()
            await shop_view._on_back_click(inter_back2)
            self.assertIsInstance(
                inter_back2.response.edit_message.call_args.kwargs["view"],
                RoleMenuView,
            )

            # Navigate to subrole menu and back
            inter_btn3 = MagicMock(spec=discord.Interaction)
            inter_btn3.guild = guild
            inter_btn3.user = member
            inter_btn3.response = MagicMock()
            inter_btn3.response.edit_message = AsyncMock()
            await menu_view.subrole_menu_button.callback(inter_btn3)
            sub_view = inter_btn3.response.edit_message.call_args.kwargs["view"]
            self.assertIsInstance(sub_view, SubRoleView)

            inter_back3 = MagicMock(spec=discord.Interaction)
            inter_back3.guild = guild
            inter_back3.user = member
            inter_back3.response = MagicMock()
            inter_back3.response.edit_message = AsyncMock()
            await sub_view._on_back_click(inter_back3)
            self.assertIsInstance(
                inter_back3.response.edit_message.call_args.kwargs["view"],
                RoleMenuView,
            )
        finally:
            await bot.close()

    async def test_admin_purchase_price_setting_and_modal_validation(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            r_cosmetic = _make_role(10, "コスメ", position=2)
            guild, _ = _make_guild_and_member(guild_id, 42, {10: r_cosmetic})
            owner = SimpleNamespace(
                id=OWNER_USER_ID, roles=[], guild_permissions=discord.Permissions.none()
            )
            bot.storage.set_self_assignable_roles(guild_id, [10])

            setting_view = SelfRoleSettingView(bot, guild_id)
            inter_open = MagicMock(spec=discord.Interaction)
            inter_open.user = owner
            inter_open.guild = guild
            inter_open.response = MagicMock()
            inter_open.response.edit_message = AsyncMock()
            await setting_view.purchase_price_button.callback(inter_open)

            price_view = inter_open.response.edit_message.call_args.kwargs["view"]
            self.assertIsInstance(price_view, SelfRolePurchaseSettingView)

            # Set valid price 1500
            modal = SelfRolePriceModal(bot, guild_id, r_cosmetic, price_view)
            modal.price_input._value = "1500"
            inter_modal = MagicMock(spec=discord.Interaction)
            inter_modal.user = owner
            inter_modal.guild = guild
            inter_modal.response = MagicMock()
            inter_modal.response.defer = AsyncMock()
            inter_modal.response.edit_message = AsyncMock()
            inter_modal.edit_original_response = AsyncMock()
            await modal.on_submit(inter_modal)
            self.assertEqual(
                bot.storage.get_self_role_purchase_prices(guild_id), {10: 1500}
            )

            # Invalid negative price rejected
            modal_bad = SelfRolePriceModal(bot, guild_id, r_cosmetic, price_view)
            modal_bad.price_input._value = "-10"
            inter_bad = MagicMock(spec=discord.Interaction)
            inter_bad.user = owner
            inter_bad.guild = guild
            inter_bad.response = MagicMock()
            inter_bad.response.send_message = AsyncMock()
            await modal_bad.on_submit(inter_bad)
            inter_bad.response.send_message.assert_awaited_once()
            self.assertEqual(
                bot.storage.get_self_role_purchase_prices(guild_id), {10: 1500}
            )

            # 0 disables purchase
            modal_zero = SelfRolePriceModal(bot, guild_id, r_cosmetic, price_view)
            modal_zero.price_input._value = "0"
            inter_zero = MagicMock(spec=discord.Interaction)
            inter_zero.user = owner
            inter_zero.guild = guild
            inter_zero.response = MagicMock()
            inter_zero.response.defer = AsyncMock()
            inter_zero.response.edit_message = AsyncMock()
            inter_zero.edit_original_response = AsyncMock()
            await modal_zero.on_submit(inter_zero)
            self.assertEqual(bot.storage.get_self_role_purchase_prices(guild_id), {})
        finally:
            await bot.close()

    async def test_onetime_purchase_free_toggle_refund_and_double_buy_guard(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            r_vip = _make_role(20, "買い切りVIP", position=5)
            guild, member = _make_guild_and_member(guild_id, 42, {20: r_vip})

            bot.storage.set_self_assignable_roles(guild_id, [20])
            bot.storage.set_self_role_purchase_price(guild_id, 20, 1000)

            # Before purchase: not eligible for free toggle
            eligible_before, _ = resolve_user_eligible_roles(
                bot.storage, guild, member
            )
            self.assertEqual(eligible_before, [])

            # Insufficient balance: rejected, balance unchanged
            bot.storage.set_tadocoin(guild_id, member.id, 400)
            shop_items = resolve_one_time_shop_roles(bot.storage, guild, member)
            shop_view = OneTimeRoleShopView(bot, guild_id, member.id, shop_items)

            inter_poor = MagicMock(spec=discord.Interaction)
            inter_poor.guild = guild
            inter_poor.user = member
            inter_poor.data = {"values": ["20"]}
            inter_poor.response = MagicMock()
            inter_poor.response.defer = AsyncMock()
            inter_poor.followup = MagicMock()
            inter_poor.followup.send = AsyncMock()
            await shop_view._on_select(inter_poor)
            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 400)
            self.assertNotIn(r_vip, member.roles)

            # Discord add_roles failure -> full refund and no purchase record
            bot.storage.set_tadocoin(guild_id, member.id, 1500)
            member.add_roles.side_effect = discord.Forbidden(MagicMock(), "Missing perms")
            inter_fail = MagicMock(spec=discord.Interaction)
            inter_fail.guild = guild
            inter_fail.user = member
            inter_fail.data = {"values": ["20"]}
            inter_fail.response = MagicMock()
            inter_fail.response.defer = AsyncMock()
            inter_fail.followup = MagicMock()
            inter_fail.followup.send = AsyncMock()
            await shop_view._on_select(inter_fail)
            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 1500)
            self.assertEqual(
                bot.storage.get_user_purchased_roles(guild_id, member.id), set()
            )

            # Restore normal add_roles and purchase successfully
            member.add_roles.side_effect = lambda *rs, **kw: [
                member.roles.append(r) for r in rs if r not in member.roles
            ]
            inter_buy = MagicMock(spec=discord.Interaction)
            inter_buy.guild = guild
            inter_buy.user = member
            inter_buy.data = {"values": ["20"]}
            inter_buy.response = MagicMock()
            inter_buy.response.defer = AsyncMock()
            inter_buy.edit_original_response = AsyncMock()
            await shop_view._on_select(inter_buy)

            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 500)
            self.assertIn(r_vip, member.roles)
            self.assertEqual(
                bot.storage.get_user_purchased_roles(guild_id, member.id), {20}
            )

            # User can now freely remove and re-add in SelfRoleToggleView (0 cost)
            eligible_after, current_after = resolve_user_eligible_roles(
                bot.storage, guild, member
            )
            self.assertEqual([r.id for r in eligible_after], [20])
            toggle_view = SelfRoleToggleView(
                bot, guild_id, member.id, eligible_after, current_after
            )

            # Remove role
            inter_rem = MagicMock(spec=discord.Interaction)
            inter_rem.guild = guild
            inter_rem.user = member
            inter_rem.data = {"values": []}
            inter_rem.response = MagicMock()
            inter_rem.response.defer = AsyncMock()
            inter_rem.edit_original_response = AsyncMock()
            await toggle_view._on_select(inter_rem, {20})
            self.assertNotIn(r_vip, member.roles)
            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 500)

            # Even when unequipped, user cannot double-buy in shop
            inter_dup = MagicMock(spec=discord.Interaction)
            inter_dup.guild = guild
            inter_dup.user = member
            inter_dup.data = {"values": ["20"]}
            inter_dup.response = MagicMock()
            inter_dup.response.defer = AsyncMock()
            inter_dup.followup = MagicMock()
            inter_dup.followup.send = AsyncMock()
            await shop_view._on_select(inter_dup)
            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 500)
            inter_dup.followup.send.assert_awaited_once()

            # Re-add role for free
            toggle_view2 = SelfRoleToggleView(
                bot, guild_id, member.id, eligible_after, set()
            )
            inter_add = MagicMock(spec=discord.Interaction)
            inter_add.guild = guild
            inter_add.user = member
            inter_add.data = {"values": ["20"]}
            inter_add.response = MagicMock()
            inter_add.response.defer = AsyncMock()
            inter_add.edit_original_response = AsyncMock()
            await toggle_view2._on_select(inter_add, {20})
            self.assertIn(r_vip, member.roles)
            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 500)
        finally:
            await bot.close()

    def test_backup_sync_and_restore_includes_purchase_prices_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            backup_path = Path(tmp) / "role_toggle_backup.json"

            storage1 = ProxyStorage(db_path, role_backup_path=backup_path)
            try:
                storage1.set_self_assignable_roles(100, [10, 20])
                storage1.set_self_role_purchase_price(100, 20, 1200)
                storage1.record_user_toggleable_roles(100, 42, [10])
                storage1.record_user_purchased_role(100, 42, 20, price_paid=1200)
            finally:
                storage1.close()

            raw = json.loads(backup_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["guilds"]["100"]["purchase_prices"], {"20": 1200})
            self.assertEqual(raw["guilds"]["100"]["purchased_users"], {"42": [20]})

            # Simulate DB loss and auto-restore from backup
            db_path.unlink()
            storage2 = ProxyStorage(db_path, role_backup_path=backup_path)
            try:
                self.assertEqual(
                    storage2.get_guild_settings(100).self_assignable_role_ids,
                    (10, 20),
                )
                self.assertEqual(
                    storage2.get_self_role_purchase_prices(100), {20: 1200}
                )
                self.assertEqual(storage2.get_user_toggleable_roles(100, 42), {10})
                self.assertEqual(storage2.get_user_purchased_roles(100, 42), {20})
            finally:
                storage2.close()


if __name__ == "__main__":
    unittest.main()
