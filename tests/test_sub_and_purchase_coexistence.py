"""同じロールで買い切り購入（付け外し可能）とサブスクを共存させる機能のテスト。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from yajubot.bot import YajuBot
from yajubot.cogs.admin import (
    SelfRoleConfirmView,
    SelfRoleSettingView,
    SubRoleConfirmView,
    SubRoleCostModal,
    SubRolePlanView,
)
from yajubot.cogs.roles import (
    OneTimeRoleShopView,
    resolve_one_time_shop_roles,
    resolve_user_eligible_roles,
)
from yajubot.cogs.tadocoin import (
    SubRoleView,
    process_sub_role_billing,
    revoke_deleted_sub_role,
)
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
    guild.unavailable = False
    guild.me = SimpleNamespace(id=999999, top_role=bot_top, guild_permissions=discord.Permissions(manage_roles=True))
    guild.get_role.side_effect = lambda rid: roles_map.get(rid)
    guild.get_member.side_effect = lambda uid: member if uid == user_id else None
    guild.fetch_member = AsyncMock(
        side_effect=lambda uid: guild.me if uid == 999999 else member
    )
    guild.channels = []
    return guild, member


def _make_owner() -> SimpleNamespace:
    return SimpleNamespace(
        id=OWNER_USER_ID,
        roles=[],
        guild_permissions=discord.Permissions(administrator=True),
        top_role=_make_role(1000, "OwnerTop", position=200),
    )


def _make_interaction(guild: MagicMock, user: object, *, data: dict | None = None) -> MagicMock:
    inter = MagicMock(spec=discord.Interaction)
    inter.guild = guild
    inter.user = user
    inter.data = data or {}
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.edit_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.response.is_done.return_value = False
    inter.edit_original_response = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    return inter


class SubAndPurchaseCoexistenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_admin_can_register_same_role_as_both_self_assignable_and_sub_plan(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            r_both1 = _make_role(10, "共存ロール1", position=5)
            r_both2 = _make_role(20, "共存ロール2", position=6)
            r_warn = _make_role(30, "警告権限共存", discord.Permissions(send_messages=True), position=7)
            guild, _ = _make_guild_and_member(
                guild_id, 42, {10: r_both1, 20: r_both2, 30: r_warn}
            )
            owner = _make_owner()

            # 1) 先に付け外し可能ロール・買い切り価格あり -> サブスクプランにも登録可能
            bot.storage.set_self_assignable_roles(guild_id, [10])
            bot.storage.set_self_role_purchase_price(guild_id, 10, 1000)

            sub_view = SubRolePlanView(bot, guild_id)
            inter_sub_select = _make_interaction(guild, owner)
            original_callback = sub_view.role_select.callback.callback
            select_mock = MagicMock(spec=discord.ui.RoleSelect)
            select_mock.values = [r_both1]
            await original_callback(sub_view, inter_sub_select, select_mock)
            inter_sub_select.response.send_modal.assert_awaited_once()

            sub_modal = SubRoleCostModal(bot, guild_id, r_both1, sub_view)
            sub_modal.cost_input._value = "250"
            inter_sub_modal = _make_interaction(guild, owner)
            await sub_modal.on_submit(inter_sub_modal)
            self.assertEqual(bot.storage.get_sub_role_plans(guild_id), {10: 250})
            self.assertEqual(bot.storage.get_self_role_purchase_prices(guild_id), {10: 1000})

            # 2) 先にサブスクプランあり -> 付け外し可能ロールにも登録可能
            bot.storage.set_sub_role_plan(guild_id, 20, 300)
            self_view = SelfRoleSettingView(bot, guild_id)
            inter_self = _make_interaction(guild, owner)
            select_mock2 = MagicMock(spec=discord.ui.RoleSelect)
            select_mock2.values = [r_both2]
            await self_view.self_role_select.callback.callback(self_view, inter_self, select_mock2)
            self.assertIn(20, bot.storage.get_guild_settings(guild_id).self_assignable_role_ids)
            self.assertEqual(bot.storage.get_sub_role_plans(guild_id)[20], 300)

            # 3) 警告権限あり確認ビュー経由でも共存登録可能（SelfRoleConfirmView / SubRoleConfirmView）
            bot.storage.set_sub_role_plan(guild_id, 30, 400)
            self_confirm = SelfRoleConfirmView(bot, guild_id, [30])
            inter_sc = _make_interaction(guild, owner)
            await self_confirm.confirm_button.callback(inter_sc)
            self.assertIn(30, bot.storage.get_guild_settings(guild_id).self_assignable_role_ids)

            sub_confirm = SubRoleConfirmView(bot, guild_id, r_warn, 500, sub_view)
            inter_subc = _make_interaction(guild, owner)
            await sub_confirm.confirm_button.callback(inter_subc)
            self.assertEqual(bot.storage.get_sub_role_plans(guild_id)[30], 500)
        finally:
            await bot.close()

    async def test_user_flows_for_coexisting_role(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            r_both = _make_role(10, "共存VIP", position=5)
            r_sub_only = _make_role(20, "サブスク専用", position=4)
            guild, member = _make_guild_and_member(
                guild_id, 42, {10: r_both, 20: r_sub_only}
            )
            bot.storage.set_self_assignable_roles(guild_id, [10])
            bot.storage.set_self_role_purchase_price(guild_id, 10, 1000)
            bot.storage.set_sub_role_plan(guild_id, 10, 200)
            bot.storage.set_sub_role_plan(guild_id, 20, 300)

            # 無料所持ユーザー: 共存ロールは付け外し可能、サブスク専用ロールは不可
            member.roles = [r_both, r_sub_only]
            eligible, _ = resolve_user_eligible_roles(bot.storage, guild, member)
            self.assertEqual([r.id for r in eligible], [10])

            # サブスク契約中のユーザー: 付け外し不可、買い切りショップでは未購入扱い
            member.roles = [r_both]
            bot.storage.subscribe_user_role(guild_id, member.id, 10, int(time.time()) + 3600)
            eligible_sub, _ = resolve_user_eligible_roles(bot.storage, guild, member)
            self.assertEqual(eligible_sub, [])

            shop_items = resolve_one_time_shop_roles(bot.storage, guild, member)
            self.assertEqual([(r.id, price, owned) for r, price, owned in shop_items], [(10, 1000, False)])

            # サブスク契約中から買い切り購入 -> サブスク自動解約 & 付け外し可能になる
            bot.storage.set_tadocoin(guild_id, member.id, 1500)
            shop_view = OneTimeRoleShopView(bot, guild_id, member.id, shop_items)
            inter_buy = _make_interaction(guild, member, data={"values": ["10:1000"]})
            await shop_view._on_select(inter_buy)

            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 500)
            self.assertIn(10, bot.storage.get_user_purchased_roles(guild_id, member.id))
            self.assertNotIn(10, bot.storage.get_user_subscriptions(guild_id, member.id))
            eligible_bought, _ = resolve_user_eligible_roles(bot.storage, guild, member)
            self.assertEqual([r.id for r in eligible_bought], [10])

            # 買い切り購入済みユーザーはサブスクに二重加入できない
            sub_view = SubRoleView(
                bot,
                guild,
                member.id,
                bot.storage.get_sub_role_plans(guild_id),
                bot.storage.get_user_subscriptions(guild_id, member.id),
            )
            inter_sub_dup = _make_interaction(guild, member, data={"values": ["join:10:200"]})
            await sub_view._on_select(inter_sub_dup)
            self.assertEqual(bot.storage.get_tadocoin_balance(guild_id, member.id), 500)
            self.assertNotIn(10, bot.storage.get_user_subscriptions(guild_id, member.id))
            inter_sub_dup.followup.send.assert_awaited_once()
        finally:
            await bot.close()

    async def test_revoke_and_orphan_billing_do_not_remove_purchased_role(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            r_both = _make_role(10, "共存VIP", position=5)
            guild, member = _make_guild_and_member(guild_id, 42, {10: r_both})
            bot.get_guild = MagicMock(return_value=guild)
            member.roles = [r_both]

            # 買い切り購入済みかつサブスク契約レコードが残存している状態（エッジケース）
            bot.storage.record_user_purchased_role(guild_id, member.id, 10, price_paid=1000)
            bot.storage.subscribe_user_role(guild_id, member.id, 10, int(time.time()) - 10)

            await revoke_deleted_sub_role(bot, guild_id, 10)
            self.assertNotIn(10, bot.storage.get_user_subscriptions(guild_id, member.id))
            self.assertIn(r_both, member.roles)

            # 同様に process_sub_role_billing の is_orphaned_plan でも剥奪されない
            bot.storage.subscribe_user_role(guild_id, member.id, 10, int(time.time()) - 10)
            await process_sub_role_billing(bot)
            self.assertNotIn(10, bot.storage.get_user_subscriptions(guild_id, member.id))
            self.assertIn(r_both, member.roles)
        finally:
            await bot.close()

    def test_backup_restore_keeps_coexisting_self_role_and_price(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            backup_path = Path(tmp) / "role_toggle_backup.json"

            storage1 = ProxyStorage(db_path, role_backup_path=backup_path)
            try:
                storage1.set_self_assignable_roles(100, [10])
                storage1.set_self_role_purchase_price(100, 10, 1200)
                storage1.record_user_toggleable_roles(100, 42, [10])
                storage1.set_sub_role_plan(100, 10, 250)
            finally:
                storage1.close()

            raw = json.loads(backup_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["guilds"]["100"]["self_assignable_role_ids"], [10])
            self.assertEqual(raw["guilds"]["100"]["purchase_prices"], {"10": 1200})

            # DB を再生成し、サブスクプランがある状態でバックアップ復元しても消されないことを確認
            db_path.unlink()
            backup_bytes = backup_path.read_bytes()
            storage2 = ProxyStorage(db_path, role_backup_path=backup_path)
            try:
                storage2.set_sub_role_plan(100, 10, 250)
                backup_path.write_bytes(backup_bytes)
                storage2.restore_role_toggle_backup(guild_id=100)
                self.assertEqual(storage2.get_guild_settings(100).self_assignable_role_ids, (10,))
                self.assertEqual(storage2.get_self_role_purchase_prices(100), {10: 1200})
                self.assertEqual(storage2.get_user_toggleable_roles(100, 42), {10})
            finally:
                storage2.close()


if __name__ == "__main__":
    unittest.main()
