"""Tatsu サーバーポイント → タドコイン移行システムの単体テスト。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from yajubot.bot import YajuBot
from yajubot.cogs.admin import AdminPanelView
from yajubot.cogs.tadocoin import (
    TATSU_MIGRATE_MULTIPLIER,
    TadocoinCog,
    TatsuApiError,
    TatsuMigrateConfirmView,
)
from yajubot.config import BotConfig, load_config
from yajubot.storage import OWNER_USER_ID, ProxyStorage


def _make_guild_and_member(guild_id: int, user_id: int) -> tuple[MagicMock, MagicMock]:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = []
    member.guild_permissions = discord.Permissions.none()

    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "TestGuild"
    guild.owner_id = OWNER_USER_ID
    return guild, member


class TatsuMigrationTest(unittest.IsolatedAsyncioTestCase):
    def test_load_config_tatsu_api_key(self) -> None:
        cfg_none = load_config({"DISCORD_TOKEN": "tok", "TATSU_API_KEY": "   "}, env_file=None)
        self.assertIsNone(cfg_none.tatsu_api_key)

        cfg_set = load_config(
            {"DISCORD_TOKEN": "tok", "TATSU_API_KEY": "  tatsu_secret_123  "},
            env_file=None,
        )
        self.assertEqual(cfg_set.tatsu_api_key, "tatsu_secret_123")
        self.assertNotIn("tatsu_secret_123", repr(cfg_set))

    def test_storage_try_complete_tatsu_migration_is_atomic_and_once(self) -> None:
        storage = ProxyStorage(":memory:")
        try:
            # 0以下は失敗し履歴も残らない
            ok0, granted0, bal0 = storage.try_complete_tatsu_migration(100, 42, 0)
            self.assertFalse(ok0)
            self.assertEqual((granted0, bal0), (0, 0))
            self.assertFalse(storage.has_tatsu_migrated(100, 42))

            # 初回は成功して 15倍付与
            ok1, granted1, bal1 = storage.try_complete_tatsu_migration(
                100, 42, 200, multiplier=TATSU_MIGRATE_MULTIPLIER
            )
            self.assertTrue(ok1)
            self.assertEqual(granted1, 3000)
            self.assertEqual(bal1, 3000)
            self.assertTrue(storage.has_tatsu_migrated(100, 42))

            # 2回目は拒否され残高不変
            ok2, granted2, bal2 = storage.try_complete_tatsu_migration(
                100, 42, 999, multiplier=TATSU_MIGRATE_MULTIPLIER
            )
            self.assertFalse(ok2)
            self.assertEqual((granted2, bal2), (0, 3000))
            self.assertEqual(storage.get_tadocoin_balance(100, 42), 3000)
        finally:
            storage.close()

    async def test_admin_panel_toggle_tatsu_migration(self) -> None:
        bot = YajuBot(BotConfig(token="dummy"), storage=ProxyStorage(":memory:"))
        try:
            guild_id = 100
            owner = SimpleNamespace(
                id=OWNER_USER_ID, roles=[], guild_permissions=discord.Permissions.none()
            )
            panel = AdminPanelView(bot, guild_id)
            self.assertTrue(bot.storage.get_guild_settings(guild_id).tatsu_migration_enabled)

            inter = MagicMock(spec=discord.Interaction)
            inter.user = owner
            inter.response = MagicMock()
            inter.response.edit_message = AsyncMock()
            await panel.toggle_tatsu_migration.callback(inter)
            self.assertFalse(bot.storage.get_guild_settings(guild_id).tatsu_migration_enabled)

            await panel.toggle_tatsu_migration.callback(inter)
            self.assertTrue(bot.storage.get_guild_settings(guild_id).tatsu_migration_enabled)
        finally:
            await bot.close()

    async def test_tatsu_migrate_flow_toctou_and_failure_guards(self) -> None:
        bot = YajuBot(
            BotConfig(token="dummy", tatsu_api_key="secret-key"),
            storage=ProxyStorage(":memory:"),
        )
        try:
            cog = TadocoinCog(bot)
            guild, member = _make_guild_and_member(100, 42)

            # 1. 停止中は拒否
            bot.storage.set_tatsu_migration_enabled(100, False)
            inter_off = MagicMock(spec=discord.Interaction)
            inter_off.guild = guild
            inter_off.user = member
            inter_off.response = MagicMock()
            inter_off.response.send_message = AsyncMock()
            await cog.tatsu_migrate.callback(cog, inter_off)
            self.assertIn("停止中", inter_off.response.send_message.call_args.args[0])
            bot.storage.set_tatsu_migration_enabled(100, True)

            # 2. 0pt 時は実行権を消費しない
            with patch(
                "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                new=AsyncMock(return_value=0),
            ):
                inter_zero = MagicMock(spec=discord.Interaction)
                inter_zero.guild = guild
                inter_zero.user = member
                inter_zero.response = MagicMock()
                inter_zero.response.defer = AsyncMock()
                inter_zero.followup = MagicMock()
                inter_zero.followup.send = AsyncMock()
                await cog.tatsu_migrate.callback(cog, inter_zero)
                self.assertFalse(bot.storage.has_tatsu_migrated(100, 42))

            # 3. プレビュー表示 (1000pt)
            with patch(
                "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                new=AsyncMock(return_value=1000),
            ):
                inter_prev = MagicMock(spec=discord.Interaction)
                inter_prev.guild = guild
                inter_prev.user = member
                inter_prev.response = MagicMock()
                inter_prev.response.defer = AsyncMock()
                inter_prev.followup = MagicMock()
                inter_prev.followup.send = AsyncMock()
                await cog.tatsu_migrate.callback(cog, inter_prev)
                confirm_view = inter_prev.followup.send.call_args.kwargs["view"]
                self.assertIsInstance(confirm_view, TatsuMigrateConfirmView)

            # 4. 他人は操作不可
            other = MagicMock(spec=discord.Member)
            other.id = 999
            inter_other = MagicMock(spec=discord.Interaction)
            inter_other.guild = guild
            inter_other.user = other
            inter_other.response = MagicMock()
            inter_other.response.send_message = AsyncMock()
            await confirm_view.confirm_button.callback(inter_other)
            inter_other.response.send_message.assert_awaited_once()

            # 5. PATCH 失敗時はタドコイン付与も移行済み記録も行わない
            with (
                patch(
                    "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                    new=AsyncMock(return_value=1000),
                ),
                patch(
                    "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                    new=AsyncMock(side_effect=TatsuApiError("減算エラー")),
                ),
            ):
                inter_fail = MagicMock(spec=discord.Interaction)
                inter_fail.guild = guild
                inter_fail.user = member
                inter_fail.response = MagicMock()
                inter_fail.response.defer = AsyncMock()
                inter_fail.followup = MagicMock()
                inter_fail.followup.send = AsyncMock()
                await confirm_view.confirm_button.callback(inter_fail)
                self.assertEqual(bot.storage.get_tadocoin_balance(100, 42), 0)
                self.assertFalse(bot.storage.has_tatsu_migrated(100, 42))

            # 6. TOCTOU 対策: 確定時に 200pt に減っていたら 199pt + 1pt（センチネル分割）で 200pt 減算＆ 200*15=3000 付与
            with (
                patch(
                    "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                    new=AsyncMock(return_value=200),
                ),
                patch(
                    "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                    new=AsyncMock(side_effect=[1, 0]),
                ) as mock_deduct,
            ):
                inter_ok = MagicMock(spec=discord.Interaction)
                inter_ok.guild = guild
                inter_ok.user = member
                inter_ok.response = MagicMock()
                inter_ok.response.defer = AsyncMock()
                inter_ok.edit_original_response = AsyncMock()
                await confirm_view.confirm_button.callback(inter_ok)

                self.assertEqual(mock_deduct.await_count, 2)
                self.assertEqual(mock_deduct.await_args_list[0].args, ("secret-key", 100, 42, 199))
                self.assertEqual(mock_deduct.await_args_list[1].args, ("secret-key", 100, 42, 1))
                self.assertEqual(bot.storage.get_tadocoin_balance(100, 42), 3000)
                self.assertTrue(bot.storage.has_tatsu_migrated(100, 42))

            # 7. 2回目のコマンド実行は拒否される
            inter_again = MagicMock(spec=discord.Interaction)
            inter_again.guild = guild
            inter_again.user = member
            inter_again.response = MagicMock()
            inter_again.response.send_message = AsyncMock()
            await cog.tatsu_migrate.callback(cog, inter_again)
            self.assertIn("実行済み", inter_again.response.send_message.call_args.args[0])
        finally:
            await bot.close()


if __name__ == "__main__":
    unittest.main()
