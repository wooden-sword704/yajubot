"""代理送信・管理パネル以外のコマンド使用チャンネル制限機能のテスト。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from yajubot.bot import YajuBot, YajuCommandTree
from yajubot.cogs.admin import (
    FunCommandChannelView,
    build_fun_command_channels_embed,
    build_settings_embed,
)
from yajubot.config import BotConfig
from yajubot.storage import ProxyStorage, is_fun_command_allowed_in_channel


class FunCommandChannelStorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.storage = ProxyStorage(self.db_path)
        self.guild_id = 100

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def test_default_allows_all_channels(self) -> None:
        settings = self.storage.get_guild_settings(self.guild_id)
        self.assertEqual(settings.fun_command_channel_ids, ())
        self.assertFalse(settings.fun_command_channels_inverted)
        ch = SimpleNamespace(id=500, parent_id=None, category_id=900)
        self.assertTrue(is_fun_command_allowed_in_channel(settings, ch))

    def test_allow_mode_matches_channel_thread_and_category(self) -> None:
        settings = self.storage.set_fun_command_channels(self.guild_id, [500, 900])
        self.assertEqual(settings.fun_command_channel_ids, (500, 900))
        self.assertFalse(settings.fun_command_channels_inverted)

        # 直接指定されたテキストチャンネル
        self.assertTrue(
            is_fun_command_allowed_in_channel(
                settings, SimpleNamespace(id=500, parent_id=None, category_id=800)
            )
        )
        # 指定チャンネル配下のスレッド
        self.assertTrue(
            is_fun_command_allowed_in_channel(
                settings, SimpleNamespace(id=501, parent_id=500, category_id=None)
            )
        )
        # 指定カテゴリ配下のチャンネル
        self.assertTrue(
            is_fun_command_allowed_in_channel(
                settings, SimpleNamespace(id=600, parent_id=None, category_id=900)
            )
        )
        # 指定カテゴリ配下チャンネルのスレッド
        parent_ch = SimpleNamespace(id=600, category_id=900)
        self.assertTrue(
            is_fun_command_allowed_in_channel(
                settings,
                SimpleNamespace(id=601, parent_id=600, category_id=None, parent=parent_ch),
            )
        )
        # 対象外チャンネル
        self.assertFalse(
            is_fun_command_allowed_in_channel(
                settings, SimpleNamespace(id=700, parent_id=None, category_id=800)
            )
        )

    def test_inverted_block_mode(self) -> None:
        self.storage.set_fun_command_channels(self.guild_id, [500])
        settings = self.storage.set_fun_command_channels_inverted(self.guild_id, True)
        self.assertTrue(settings.fun_command_channels_inverted)

        # 指定チャンネルは禁止
        self.assertFalse(
            is_fun_command_allowed_in_channel(
                settings, SimpleNamespace(id=500, parent_id=None, category_id=800)
            )
        )
        # それ以外は許可
        self.assertTrue(
            is_fun_command_allowed_in_channel(
                settings, SimpleNamespace(id=700, parent_id=None, category_id=800)
            )
        )

    def test_persistence_across_reopen(self) -> None:
        self.storage.set_fun_command_channels(self.guild_id, [111, 222])
        self.storage.set_fun_command_channels_inverted(self.guild_id, True)
        self.storage.close()

        reopened = ProxyStorage(self.db_path)
        try:
            settings = reopened.get_guild_settings(self.guild_id)
            self.assertEqual(settings.fun_command_channel_ids, (111, 222))
            self.assertTrue(settings.fun_command_channels_inverted)
        finally:
            reopened.close()


class CommandTreeChannelRestrictionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_path = Path(self._tmp.name) / "test.db"
        self.storage = ProxyStorage(db_path)
        self.guild_id = 200
        self.allowed_channel_id = 300
        self.blocked_channel_id = 400
        self.storage.set_allow_general_users(self.guild_id, True)
        self.storage.set_fun_command_channels(self.guild_id, [self.allowed_channel_id])

        config = BotConfig(token="dummy", guild_id=self.guild_id, log_level="INFO")
        self.bot = YajuBot(config, storage=self.storage)
        self.tree: YajuCommandTree = self.bot.tree  # type: ignore[assignment]

    async def asyncTearDown(self) -> None:
        await self.bot.close()
        self.storage.close()
        self._tmp.cleanup()

    def _make_interaction(
        self,
        command_name: str,
        channel_id: int,
        *,
        root_parent_name: str | None = None,
        interaction_type: discord.InteractionType = discord.InteractionType.application_command,
    ) -> MagicMock:
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild_id = self.guild_id
        interaction.type = interaction_type
        interaction.channel = SimpleNamespace(id=channel_id, parent_id=None, category_id=None)
        interaction.user = SimpleNamespace(
            id=10,
            roles=[],
            guild_permissions=discord.Permissions(administrator=False),
        )
        root_parent = SimpleNamespace(name=root_parent_name) if root_parent_name else None
        interaction.command = SimpleNamespace(name=command_name, root_parent=root_parent)
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_non_proxy_commands_blocked_outside_allowed_channel(self) -> None:
        for cmd in (
            "omikuji",
            "chinpokodance",
            "ikisugi",
            "mur",
            "slot",
            "tadocoin",
            "leaderboard",
            "othello",
            "poker",
            "shinkei",
            "translate",
            "[令和最新版]ガバガバ翻訳",
            "ping",
            "info",
        ):
            interaction = self._make_interaction(cmd, self.blocked_channel_id)
            ok = await self.tree.interaction_check(interaction)
            self.assertFalse(ok, msg=f"{cmd} should be blocked")
            interaction.response.send_message.assert_awaited_once()
            sent_msg = interaction.response.send_message.call_args.args[0]
            self.assertIn(f"<#{self.allowed_channel_id}>", sent_msg)

    async def test_non_proxy_commands_allowed_inside_allowed_channel(self) -> None:
        for cmd in ("omikuji", "chinpokodance", "ikisugi", "othello"):
            interaction = self._make_interaction(cmd, self.allowed_channel_id)
            ok = await self.tree.interaction_check(interaction)
            self.assertTrue(ok, msg=f"{cmd} should be allowed")
            interaction.response.send_message.assert_not_awaited()

    async def test_proxy_and_admin_commands_are_exempt(self) -> None:
        for cmd, root_parent in (
            ("proxy", None),
            ("say", None),
            ("media", None),
            ("返信先にセット", None),
            ("メッセージを削除", None),
            ("メッセージを編集", None),
            ("panel", "admin"),
            ("roulette", None),
            ("admin-roulette", None),
            ("speaker_request", None),
            ("role", None),
            ("help", None),
            ("tatsu_migrate", None),
        ):
            interaction = self._make_interaction(
                cmd,
                self.blocked_channel_id,
                root_parent_name=root_parent,
            )
            ok = await self.tree.interaction_check(interaction)
            self.assertTrue(ok, msg=f"{cmd} should be exempt")
            interaction.response.send_message.assert_not_awaited()

    async def test_autocomplete_returns_false_without_sending_message(self) -> None:
        interaction = self._make_interaction(
            "omikuji",
            self.blocked_channel_id,
            interaction_type=discord.InteractionType.autocomplete,
        )
        ok = await self.tree.interaction_check(interaction)
        self.assertFalse(ok)
        interaction.response.send_message.assert_not_awaited()

    async def test_admin_embed_and_view(self) -> None:
        settings = self.storage.get_guild_settings(self.guild_id)
        panel_embed = build_settings_embed(settings)
        field_names = [f.name for f in panel_embed.fields]
        self.assertIn("コマンド使用チャンネル制限（代理送信以外）", field_names)

        sub_embed = build_fun_command_channels_embed(settings)
        self.assertIn("コマンド使用チャンネル制限", sub_embed.title or "")

        view = FunCommandChannelView(self.bot, self.guild_id)
        try:
            self.assertFalse(view._displayed_inverted)
        finally:
            view.stop()


if __name__ == "__main__":
    unittest.main()
