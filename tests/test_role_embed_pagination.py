"""ロール設定・ロール関連コマンドの Embed ページ分割テスト。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from yajubot.bot import YajuBot
from yajubot.cogs.admin import (
    ROLE_LIST_PAGE_SIZE,
    SelfRolePurchaseSettingView,
    SelfRoleSettingView,
    SubRolePlanView,
    build_self_role_setting_embed,
    build_sub_role_plan_embed,
)
from yajubot.cogs.roles import (
    OneTimeRoleShopView,
    build_one_time_shop_embed,
    build_user_role_panel_embed,
)
from yajubot.cogs.tadocoin import SubRoleView, build_sub_role_embed
from yajubot.config import BotConfig
from yajubot.storage import OWNER_USER_ID, ProxyStorage


def _make_role(role_id: int, name: str | None = None, *, position: int = 1) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name or f"Role{role_id}"
    role.mention = f"<@&{role_id}>"
    role.permissions = discord.Permissions.none()
    role.is_default.return_value = False
    role.managed = False
    role.position = position
    return role


def _make_interaction(guild: MagicMock, user: object) -> MagicMock:
    inter = MagicMock(spec=discord.Interaction)
    inter.guild = guild
    inter.user = user
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.edit_message = AsyncMock()
    return inter


class RoleEmbedPaginationTest(unittest.IsolatedAsyncioTestCase):
    async def test_admin_self_role_and_sub_plan_pagination(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            rids = [1_000_000_000_000_000_000 + i for i in range(25)]
            roles_map = {rid: _make_role(rid, f"R{i}", position=i + 1) for i, rid in enumerate(rids)}
            guild = MagicMock(spec=discord.Guild)
            guild.id = guild_id
            guild.get_role.side_effect = lambda rid: roles_map.get(rid)
            owner = SimpleNamespace(
                id=OWNER_USER_ID,
                roles=[],
                guild_permissions=discord.Permissions(administrator=True),
            )

            bot.storage.set_self_assignable_roles(guild_id, rids)
            for i, rid in enumerate(rids):
                bot.storage.set_self_role_purchase_price(guild_id, rid, 1000 + i)
                bot.storage.set_sub_role_plan(guild_id, rid, 200 + i)

            # build_self_role_setting_embed: 25件 -> 3ページ
            settings = bot.storage.get_guild_settings(guild_id)
            prices = bot.storage.get_self_role_purchase_prices(guild_id)
            for p in range(3):
                emb = build_self_role_setting_embed(settings, prices, page=p)
                self.assertIn(f"ページ {p + 1}/3", emb.fields[0].name)
                for f in emb.fields:
                    self.assertLessEqual(len(f.value), 1024)
            emb_p2 = build_self_role_setting_embed(settings, prices, page=2)
            self.assertIn(f"<@&{rids[20]}>", emb_p2.fields[0].value)
            self.assertIn(f"<@&{rids[24]}>", emb_p2.fields[0].value)
            self.assertNotIn(f"<@&{rids[0]}>", emb_p2.fields[0].value)

            # SelfRoleSettingView ボタン遷移
            view = SelfRoleSettingView(bot, guild_id)
            self.assertTrue(view.prev_page_button.disabled)
            self.assertFalse(view.next_page_button.disabled)
            inter_next = _make_interaction(guild, owner)
            await view.next_page_button.callback(inter_next)
            self.assertEqual(view.page, 1)
            self.assertFalse(view.prev_page_button.disabled)
            self.assertFalse(view.next_page_button.disabled)
            self.assertIn("ページ 2/3", inter_next.response.edit_message.call_args.kwargs["embed"].fields[0].name)
            inter_prev = _make_interaction(guild, owner)
            await view.prev_page_button.callback(inter_prev)
            self.assertEqual(view.page, 0)
            self.assertTrue(view.prev_page_button.disabled)

            # SelfRolePurchaseSettingView の PAGE_SIZE が Embed と一致
            self.assertEqual(SelfRolePurchaseSettingView.PAGE_SIZE, ROLE_LIST_PAGE_SIZE)
            pv = SelfRolePurchaseSettingView(bot, guild_id, guild=guild, page=1)
            select = [item for item in pv.children if isinstance(item, discord.ui.Select)][0]
            self.assertEqual(len(select.options), 10)
            self.assertEqual(select.options[0].value, str(rids[10]))

            # build_sub_role_plan_embed & SubRolePlanView
            sub_emb = build_sub_role_plan_embed(bot, guild_id, page=2)
            self.assertIn("ページ 3/3", sub_emb.fields[0].name)
            self.assertIn(f"<@&{rids[24]}>", sub_emb.fields[0].value)
            sub_view = SubRolePlanView(bot, guild_id)
            self.assertTrue(sub_view.prev_page_button.disabled)
            self.assertFalse(sub_view.next_page_button.disabled)
            inter_sn = _make_interaction(guild, owner)
            await sub_view.next_page_button.callback(inter_sn)
            self.assertEqual(sub_view.page, 1)
            self.assertIn("ページ 2/3", inter_sn.response.edit_message.call_args.kwargs["embed"].fields[0].name)
        finally:
            await bot.close()

    async def test_user_shop_sub_and_toggle_embeds_do_not_overflow(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            rids = [2_000_000_000_000_000_000 + i for i in range(60)]
            roles = [_make_role(rid, f"R{i}", position=i + 1) for i, rid in enumerate(rids)]
            roles_map = {r.id: r for r in roles}
            guild = MagicMock(spec=discord.Guild)
            guild.id = guild_id
            guild.get_role.side_effect = lambda rid: roles_map.get(rid)

            # build_user_role_panel_embed: 60件でも複数フィールド分割で全件表示・1024文字未満
            toggle_emb = build_user_role_panel_embed(roles, {rids[0], rids[59]})
            self.assertGreater(len(toggle_emb.fields), 1)
            joined = "\n".join(f.value for f in toggle_emb.fields)
            for rid in rids:
                self.assertIn(f"<@&{rid}>", joined)
            for f in toggle_emb.fields:
                self.assertLessEqual(len(f.value), 1024)

            # build_one_time_shop_embed & OneTimeRoleShopView
            shop_items = [(r, 500 + i, i < 10) for i, r in enumerate(roles[:25])]
            shop_emb0 = build_one_time_shop_embed(shop_items, 10000, page=0)
            self.assertIn("ページ 1/3", shop_emb0.fields[1].name)
            shop_emb2 = build_one_time_shop_embed(shop_items, 10000, page=2)
            self.assertIn("ページ 3/3", shop_emb2.fields[1].name)
            self.assertIn(f"<@&{rids[24]}>", shop_emb2.fields[1].value)
            # page 0 はすべて購入済みなので Select なし、page 1 は未購入ありなので Select あり
            sv0 = OneTimeRoleShopView(bot, guild_id, 42, shop_items, page=0)
            self.assertEqual([i for i in sv0.children if isinstance(i, discord.ui.Select)], [])
            sv1 = OneTimeRoleShopView(bot, guild_id, 42, shop_items, page=1)
            self.assertEqual(len([i for i in sv1.children if isinstance(i, discord.ui.Select)][0].options), 10)

            # build_sub_role_embed & SubRoleView
            plans = {r.id: 100 + i for i, r in enumerate(roles[:25])}
            subs = {r.id: 1800000000 for r in roles[:5]}
            sub_emb = build_sub_role_embed(guild, plans, subs, 10000, page=2)
            self.assertIn("ページ 3/3", sub_emb.fields[1].name)
            self.assertIn(f"<@&{rids[24]}>", sub_emb.fields[1].value)
            for f in sub_emb.fields:
                self.assertLessEqual(len(f.value), 1024)
            self.assertEqual(SubRoleView.PAGE_SIZE, 10)
        finally:
            await bot.close()


if __name__ == "__main__":
    unittest.main()
