"""Bump/Up 通知のコマンドメンションリンク生成テスト。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

from yajubot.cogs.bump_notify import BumpNotifyCog
from yajubot.storage import LogCipher, ProxyStorage


class BumpNotifyCommandLinksTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.storage = ProxyStorage(
            db_path=tmp_path / "test.db",
            cipher=LogCipher(key_path=tmp_path / ".key"),
        )
        self.bot = MagicMock()
        self.bot.storage = self.storage
        self.cog = BumpNotifyCog(self.bot)

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def test_format_command_mention_returns_links_for_all_services(self) -> None:
        expected = {
            "bump": "</bump:947088344167366698>",
            "up": "</up:1363739182672904354>",
            "dicoall": "</up:935190259111706754>",
            "dcafe": "</up:980136954169536525>",
        }
        for command_type, expected_mention in expected.items():
            with self.subTest(command_type=command_type):
                self.assertEqual(
                    self.cog._format_command_mention(1, command_type),
                    expected_mention,
                )

    async def test_send_notification_embeds_clickable_command_links(self) -> None:
        expected = {
            "bump": "</bump:947088344167366698>",
            "up": "</up:1363739182672904354>",
            "dicoall": "</up:935190259111706754>",
            "dcafe": "</up:980136954169536525>",
        }
        for command_type, expected_mention in expected.items():
            with self.subTest(command_type=command_type):
                channel = MagicMock(spec=discord.TextChannel)
                channel.guild = MagicMock(id=1)
                channel.send = AsyncMock()
                self.bot.get_channel.return_value = channel

                reminder = self.storage.upsert_bump_reminder(
                    guild_id=1,
                    command_type=command_type,
                    channel_id=10,
                    user_id=20,
                    notify_at=time.time() - 1.0,
                )
                sent = await self.cog._send_notification(reminder)
                self.assertTrue(sent)
                channel.send.assert_awaited_once()
                embed = channel.send.call_args.kwargs["embed"]
                self.assertIsNotNone(embed.description)
                self.assertIn(f"{expected_mention} で愛のパワーをください！", embed.description)
                self.assertNotIn("`/up`", embed.description)
                self.assertNotIn("`/bump`", embed.description)


if __name__ == "__main__":
    unittest.main()
