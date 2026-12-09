"""セキュリティ・排他制御・通信エラー・通貨/ロール整合性修正の単体テスト。"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from yajubot.bot import YajuBot
from yajubot.cogs.admin import (
    SelfRoleSettingView,
    SubRoleCostModal,
    SubRolePlanView,
)
from yajubot.cogs.general import GeneralCog
from yajubot.cogs.proxy import encode_proxy_author_id, extract_proxy_author_id
from yajubot.cogs.roles import (
    SelfRoleToggleView,
    _fetch_fresh_member,
    inspect_self_role,
)
from yajubot.cogs.tadocoin import (
    TATSU_MIGRATE_MULTIPLIER,
    TatsuApiError,
    TatsuMigrateConfirmView,
    revoke_deleted_sub_role,
)
from yajubot.config import BotConfig, load_config
from yajubot.storage import _SQLITE_INT64_MAX, ProxyStorage


def _make_role(
    role_id: int,
    name: str = "Role",
    *,
    position: int = 5,
    perms: discord.Permissions | None = None,
) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.mention = f"<@&{role_id}>"
    role.position = position
    role.managed = False
    role.is_default.return_value = False
    role.permissions = perms if perms is not None else discord.Permissions.none()
    role.__ge__ = lambda self, other: self.position >= other.position
    role.__gt__ = lambda self, other: self.position > other.position
    role.__le__ = lambda self, other: self.position <= other.position
    role.__lt__ = lambda self, other: self.position < other.position
    return role


class AuditFixesTest(unittest.IsolatedAsyncioTestCase):
    async def test_tatsu_migration_chunked_and_transport_recovery(self) -> None:
        bot = YajuBot(
            BotConfig(token="dummy", tatsu_api_key="secret"),
            storage=ProxyStorage(":memory:"),
        )
        try:
            guild = MagicMock(spec=discord.Guild)
            guild.id = 100
            member = MagicMock(spec=discord.Member)
            member.id = 42
            member.roles = []
            member.guild_permissions = discord.Permissions.none()

            # 1) 150,000pt -> 100,000 + 49,999 + 1 に分割減算（センチネル残置）
            view = TatsuMigrateConfirmView(bot, 100, 42)
            with (
                patch(
                    "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                    new=AsyncMock(return_value=150_000),
                ),
                patch(
                    "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                    new=AsyncMock(side_effect=[50_000, 1, 0]),
                ) as mock_deduct,
            ):
                inter = MagicMock(spec=discord.Interaction)
                inter.guild = guild
                inter.user = member
                inter.response = MagicMock()
                inter.response.defer = AsyncMock()
                inter.edit_original_response = AsyncMock()
                await view.confirm_button.callback(inter)

                self.assertEqual(mock_deduct.await_count, 3)
                self.assertEqual(mock_deduct.await_args_list[0].args, ("secret", 100, 42, 100_000))
                self.assertEqual(mock_deduct.await_args_list[1].args, ("secret", 100, 42, 49_999))
                self.assertEqual(mock_deduct.await_args_list[2].args, ("secret", 100, 42, 1))
                self.assertEqual(
                    bot.storage.get_tadocoin_balance(100, 42),
                    150_000 * TATSU_MIGRATE_MULTIPLIER,
                )

            # 2) PATCH 通信断だがサーバー側で 1000->1（センチネル残置）になっていた場合、再GETで救済して残り1ptも減算し付与する
            member2 = MagicMock(spec=discord.Member)
            member2.id = 43
            member2.roles = []
            member2.guild_permissions = discord.Permissions.none()
            view2 = TatsuMigrateConfirmView(bot, 100, 43)
            with (
                patch(
                    "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                    new=AsyncMock(side_effect=[1000, 1]),
                ),
                patch(
                    "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                    new=AsyncMock(
                        side_effect=[
                            TatsuApiError("timeout", is_transport_error=True),
                            0,
                        ]
                    ),
                ),
            ):
                inter2 = MagicMock(spec=discord.Interaction)
                inter2.guild = guild
                inter2.user = member2
                inter2.response = MagicMock()
                inter2.response.defer = AsyncMock()
                inter2.edit_original_response = AsyncMock()
                await view2.confirm_button.callback(inter2)

                self.assertEqual(
                    bot.storage.get_tadocoin_balance(100, 43),
                    1000 * TATSU_MIGRATE_MULTIPLIER,
                )
                self.assertTrue(bot.storage.has_tatsu_migrated(100, 43))

            # 3) 実減算量が 0（PATCH 後に残高が減っていない）なら付与しない
            member3 = MagicMock(spec=discord.Member)
            member3.id = 44
            member3.roles = []
            member3.guild_permissions = discord.Permissions.none()
            view3 = TatsuMigrateConfirmView(bot, 100, 44)
            with (
                patch(
                    "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                    new=AsyncMock(return_value=500),
                ),
                patch(
                    "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                    new=AsyncMock(return_value=500),
                ),
            ):
                inter3 = MagicMock(spec=discord.Interaction)
                inter3.guild = guild
                inter3.user = member3
                inter3.response = MagicMock()
                inter3.response.defer = AsyncMock()
                inter3.followup = MagicMock()
                inter3.followup.send = AsyncMock()
                await view3.confirm_button.callback(inter3)

                self.assertEqual(bot.storage.get_tadocoin_balance(100, 44), 0)
                self.assertFalse(bot.storage.has_tatsu_migrated(100, 44))
        finally:
            await bot.close()

    async def test_tatsu_cancel_blocked_while_in_progress(self) -> None:
        bot = YajuBot(
            BotConfig(token="dummy", tatsu_api_key="secret"),
            storage=ProxyStorage(":memory:"),
        )
        try:
            view = TatsuMigrateConfirmView(bot, 100, 42)
            view._in_progress = True
            inter = MagicMock(spec=discord.Interaction)
            inter.user = SimpleNamespace(id=42)
            inter.response = MagicMock()
            inter.response.send_message = AsyncMock()
            await view.cancel_button.callback(inter)
            self.assertFalse(view.is_finished())
            self.assertIn("実行中", inter.response.send_message.call_args.args[0])
        finally:
            await bot.close()

    async def test_revoke_deleted_sub_role_aborts_if_plan_recreated(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild = MagicMock(spec=discord.Guild)
            guild.id = 100
            role = _make_role(500, "VIP")
            guild.get_role.return_value = role
            member = MagicMock(spec=discord.Member)
            member.id = 42
            member.roles = [role]
            member.remove_roles = AsyncMock()
            guild.fetch_member = AsyncMock(return_value=member)

            # プランが再作成された状態で revoke_deleted_sub_role が走った場合
            bot.storage.set_sub_role_plan(100, 500, 300)
            bot.storage.subscribe_user_role(100, 42, 500, int(time.time()) + 3600)

            with patch.object(bot, "get_guild", return_value=guild):
                await revoke_deleted_sub_role(bot, 100, 500)

            member.remove_roles.assert_not_awaited()
            self.assertIn(500, bot.storage.get_user_subscriptions(100, 42))
        finally:
            await bot.close()

    async def test_fetch_fresh_member_fail_closed_and_toggle_rollback(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 100
        guild.fetch_member = AsyncMock(side_effect=TimeoutError("net down"))
        member = MagicMock(spec=discord.Member)
        member.id = 42
        member.roles = []

        self.assertIs(await _fetch_fresh_member(guild, member, allow_fallback=True), member)
        self.assertIsNone(await _fetch_fresh_member(guild, member, allow_fallback=False))

        # remove_roles が TimeoutError で実際には外れていなかった場合、先行記録した履歴が巻き戻される
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            role = _make_role(777, "Color")
            guild.get_role.return_value = role
            member.roles = [role]
            member.remove_roles = AsyncMock(side_effect=TimeoutError("drop"))
            guild.fetch_member = AsyncMock(return_value=member)

            bot.storage.set_self_assignable_roles(100, [777])
            view = SelfRoleToggleView(bot, 100, 42, [role], {777})

            inter = MagicMock(spec=discord.Interaction)
            inter.guild = guild
            inter.user = member
            inter.data = {"values": []}
            inter.response = MagicMock()
            inter.response.defer = AsyncMock()
            inter.edit_original_response = AsyncMock()
            inter.followup = MagicMock()
            inter.followup.send = AsyncMock()

            await view._on_select(inter, {777})
            self.assertNotIn(777, bot.storage.get_user_toggleable_roles(100, 42))
        finally:
            await bot.close()

    def test_inspect_self_role_detects_channel_overwrites(self) -> None:
        role = _make_role(10, "SecretViewer")
        ow = discord.PermissionOverwrite(view_channel=True)
        ch = SimpleNamespace(id=1, name="staff-only", overwrites={role: ow})
        guild = SimpleNamespace(channels=[ch])

        res = inspect_self_role(role, guild=guild)  # type: ignore[arg-type]
        self.assertFalse(res.is_blocked)
        self.assertTrue(res.requires_confirmation)
        self.assertTrue(any("staff-only" in w for w in res.warning_permissions))

    async def test_admin_hierarchy_checked_on_self_role_clear_and_sub_delete(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild = MagicMock(spec=discord.Guild)
            guild.id = 100
            guild.owner_id = 1
            bot_top = _make_role(900, "BotTop", position=50)
            high_role = _make_role(200, "HighRole", position=30)
            mod_role = _make_role(100, "BotMod", position=10)
            guild.me = SimpleNamespace(top_role=bot_top)
            guild.get_role.side_effect = lambda rid: {200: high_role, 100: mod_role}.get(rid)

            bot.storage.set_admin_roles(100, [100])
            bot.storage.set_self_assignable_roles(100, [200])
            bot.storage.set_sub_role_plan(100, 200, 500)

            mod_member = MagicMock(spec=discord.Member)
            mod_member.id = 55
            mod_member.roles = [mod_role]
            mod_member.top_role = mod_role
            mod_member.guild_permissions = discord.Permissions.none()

            # 1) SelfRoleSettingView.clear_roles_button は上位ロールを含むと拒否
            sr_view = SelfRoleSettingView(bot, 100)
            inter_clear = MagicMock(spec=discord.Interaction)
            inter_clear.guild = guild
            inter_clear.user = mod_member
            inter_clear.response = MagicMock()
            inter_clear.response.defer = AsyncMock()
            inter_clear.followup = MagicMock()
            inter_clear.followup.send = AsyncMock()
            await sr_view.clear_roles_button.callback(inter_clear)
            self.assertEqual(bot.storage.get_guild_settings(100).self_assignable_role_ids, (200,))

            # 2) SubRoleCostModal で cost=0（削除）も上位ロールなら拒否
            parent = SubRolePlanView(bot, 100)
            modal = SubRoleCostModal(bot, 100, high_role, parent)
            modal.cost_input._value = "0"
            inter_sub = MagicMock(spec=discord.Interaction)
            inter_sub.guild = guild
            inter_sub.user = mod_member
            inter_sub.response = MagicMock()
            inter_sub.response.defer = AsyncMock()
            inter_sub.followup = MagicMock()
            inter_sub.followup.send = AsyncMock()
            await modal.on_submit(inter_sub)
            self.assertIn(200, bot.storage.get_sub_role_plans(100))
        finally:
            await bot.close()

    def test_storage_int64_clamp_escrow_refund_cooldown_and_backup_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            backup_path = Path(td) / "role_backup.json"
            storage = ProxyStorage(db_path, role_backup_path=backup_path)
            try:
                # INT64 clamp in try_complete_tatsu_migration
                storage.set_tadocoin(100, 1, _SQLITE_INT64_MAX - 10)
                ok, _, new_bal = storage.try_complete_tatsu_migration(100, 1, 100, multiplier=15)
                self.assertTrue(ok)
                self.assertEqual(new_bal, _SQLITE_INT64_MAX)

                # Game escrow crash recovery
                storage.upsert_game_escrow("othello:abc:2", 100, 2, 500, "othello")
                storage.upsert_game_escrow("poker:xyz:2", 100, 2, 1200, "poker")
                refunded = storage.refund_all_game_escrows()
                self.assertEqual(len(refunded), 2)
                self.assertEqual(storage.get_tadocoin_balance(100, 2), 1700)
                self.assertEqual(storage.refund_all_game_escrows(), [])

                # Persistent cooldown
                until = time.time() + 120.0
                storage.set_user_cooldown(100, 3, "chinpokodance", until, last_reward=250)
                cd = storage.get_user_cooldown(100, 3, "chinpokodance")
                self.assertIsNotNone(cd)
                assert cd is not None
                self.assertAlmostEqual(cd[0], until, places=2)
                self.assertEqual(cd[1], 250)

                # Backup restore preserves purchased_users even when role is also in sub_role_plans
                storage.record_user_purchased_role(100, 9, 888, price_paid=5000)
                storage.set_sub_role_plan(100, 888, 100)
                with storage._lock:
                    with storage._immediate_tx_locked():
                        storage._conn.execute("DELETE FROM user_purchased_roles")
                storage.restore_role_toggle_backup(100)
                self.assertIn(888, storage.get_user_purchased_roles(100, 9))
            finally:
                storage.close()

    async def test_general_kenja_cooldown_persists_across_cog_restart(self) -> None:
        storage = ProxyStorage(":memory:")
        bot1 = YajuBot(BotConfig(token="dummy"), storage=storage)
        try:
            cog1 = GeneralCog(bot1)
            inter1 = MagicMock(spec=discord.Interaction)
            inter1.guild_id = 100
            inter1.user = SimpleNamespace(id=77)
            inter1.response = MagicMock()
            inter1.response.send_message = AsyncMock()
            await cog1.chinpokodance.callback(cog1, inter1)
            bal_after_first = storage.get_tadocoin_balance(100, 77)
            self.assertGreater(bal_after_first, 0)

            # Cog を新しく作り直しても DB クールダウンが効いて再獲得できない
            cog2 = GeneralCog(bot1)
            inter2 = MagicMock(spec=discord.Interaction)
            inter2.guild_id = 100
            inter2.user = SimpleNamespace(id=77)
            inter2.response = MagicMock()
            inter2.response.send_message = AsyncMock()
            await cog2.chinpokodance.callback(cog2, inter2)
            self.assertEqual(storage.get_tadocoin_balance(100, 77), bal_after_first)
            self.assertTrue(inter2.response.send_message.call_args.kwargs.get("ephemeral"))
        finally:
            await bot1.close()

    def test_extract_proxy_author_id_rejects_foreign_webhook(self) -> None:
        spoofed = SimpleNamespace(
            id=999999,
            webhook_id=22222,
            content="hi" + encode_proxy_author_id(12345),
            components=[],
        )
        self.assertEqual(extract_proxy_author_id(spoofed), 12345)  # type: ignore[arg-type]
        self.assertIsNone(
            extract_proxy_author_id(spoofed, allowed_webhook_ids={11111})  # type: ignore[arg-type]
        )
        self.assertEqual(
            extract_proxy_author_id(spoofed, allowed_webhook_ids={22222}),  # type: ignore[arg-type]
            12345,
        )

    def test_config_bot_owner_user_id(self) -> None:
        cfg = load_config({"DISCORD_TOKEN": "tok", "BOT_OWNER_USER_ID": "123456789"}, env_file=None)
        self.assertEqual(cfg.owner_user_id, 123456789)


if __name__ == "__main__":
    unittest.main()
