"""`/media` が発信許可ロール保持者に対して attach_files 権限なしでも利用可能なことを検証するテスト。"""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from yajubot.bot import YajuBot
from yajubot.cogs.proxy import ProxyCog, ProxyError
from yajubot.config import BotConfig
from yajubot.storage import ProxyStorage


def _make_member(user_id: int, role_ids: list[int]) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = f"User{user_id}"
    member.display_avatar = SimpleNamespace(url="https://example.com/avatar.png")
    member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    member.guild_permissions = discord.Permissions(administrator=False)
    return member


class ProxyMediaPermissionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        db_path = Path(self._tmp.name) / "test.db"
        self.storage = ProxyStorage(db_path)
        self.guild_id = 1001
        self.proxy_role_id = 2001
        self.storage.set_allow_general_users(self.guild_id, True)
        self.storage.set_proxy_roles(self.guild_id, [self.proxy_role_id])

        config = BotConfig(
            token="dummy",
            guild_id=self.guild_id,
            log_level="INFO",
        )
        self.bot = YajuBot(config, storage=self.storage)
        self.cog = ProxyCog(self.bot)

    async def asyncTearDown(self) -> None:
        await self.bot.close()
        self.storage.close()
        self._tmp.cleanup()

    def _make_interaction(
        self,
        member: MagicMock,
        *,
        view_channel: bool = True,
        send_messages: bool = True,
        attach_files: bool = False,
    ) -> MagicMock:
        guild = MagicMock(spec=discord.Guild)
        guild.id = self.guild_id
        guild.emojis = []

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 3001
        channel.guild = guild
        channel.permissions_for = MagicMock(
            return_value=discord.Permissions(
                view_channel=view_channel,
                send_messages=send_messages,
                attach_files=attach_files,
                embed_links=True,
            )
        )

        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.guild_id = self.guild_id
        interaction.channel = channel
        interaction.user = member
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        interaction.delete_original_response = AsyncMock()
        return interaction

    async def test_media_proxy_allows_without_attach_files_for_proxy_role(self) -> None:
        member = _make_member(42, [self.proxy_role_id])
        interaction = self._make_interaction(member, attach_files=False)

        attachment = MagicMock(spec=discord.Attachment)
        attachment.filename = "sample.png"
        attachment.content_type = "image/png"
        attachment.size = 128
        attachment.read = AsyncMock(return_value=b"\x89PNG\r\n\x1a\n" + b"\x00" * 120)

        sent_message = MagicMock(spec=discord.WebhookMessage)
        sent_message.id = 9001

        webhook = MagicMock(spec=discord.Webhook)
        webhook.send = AsyncMock(return_value=sent_message)

        bot_user = SimpleNamespace(id=999999)

        with (
            patch.object(type(self.bot), "user", new=bot_user),
            patch.dict(
                ProxyCog.__init__.__globals__,
                {
                    "get_or_create_proxy_webhook": AsyncMock(return_value=webhook),
                    "send_audit_log": AsyncMock(),
                },
            ),
        ):
            await self.cog.media_proxy.callback(
                self.cog,
                interaction,
                file=attachment,
                message="テスト画像",
            )

        webhook.send.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()
        interaction.delete_original_response.assert_awaited_once()

    async def test_media_proxy_rejects_without_proxy_role(self) -> None:
        member = _make_member(43, [])
        interaction = self._make_interaction(member, attach_files=True)

        attachment = MagicMock(spec=discord.Attachment)
        attachment.filename = "sample.png"
        attachment.content_type = "image/png"
        attachment.size = 128

        await self.cog.media_proxy.callback(
            self.cog,
            interaction,
            file=attachment,
            message=None,
        )

        interaction.followup.send.assert_awaited_once()
        self.assertIn("ロール制限", interaction.followup.send.call_args.args[0])

    async def test_media_proxy_still_rejects_without_send_messages(self) -> None:
        member = _make_member(44, [self.proxy_role_id])
        interaction = self._make_interaction(
            member,
            send_messages=False,
            attach_files=False,
        )

        attachment = MagicMock(spec=discord.Attachment)
        attachment.filename = "sample.png"
        attachment.content_type = "image/png"
        attachment.size = 128

        await self.cog.media_proxy.callback(
            self.cog,
            interaction,
            file=attachment,
            message=None,
        )

        interaction.followup.send.assert_awaited_once()
        self.assertIn(
            "メッセージを送信する権限がないゾ",
            interaction.followup.send.call_args.args[0],
        )

    async def test_send_proxy_message_with_file_allows_without_attach_files(self) -> None:
        member = _make_member(45, [self.proxy_role_id])
        interaction = self._make_interaction(member, attach_files=False)

        sent_message = MagicMock(spec=discord.WebhookMessage)
        sent_message.id = 9002

        webhook = MagicMock(spec=discord.Webhook)
        webhook.send = AsyncMock(return_value=sent_message)
        bot_user = SimpleNamespace(id=999999)

        with (
            patch.object(type(self.bot), "user", new=bot_user),
            patch.dict(
                ProxyCog.__init__.__globals__,
                {
                    "get_or_create_proxy_webhook": AsyncMock(return_value=webhook),
                    "send_audit_log": AsyncMock(),
                },
            ),
        ):
            await self.cog.send_proxy_message(
                interaction,
                "画像付き",
                None,
                file=discord.File(io.BytesIO(b"hello"), filename="a.txt"),
            )

        webhook.send.assert_awaited_once()

    async def test_media_proxy_spoiler_and_multiple_files(self) -> None:
        member = _make_member(46, [self.proxy_role_id])
        interaction = self._make_interaction(member, attach_files=False)

        def _make_att(name: str, payload: bytes) -> MagicMock:
            att = MagicMock(spec=discord.Attachment)
            att.filename = name
            att.content_type = "image/png"
            att.size = len(payload)
            att.is_spoiler = MagicMock(return_value=False)
            att.read = AsyncMock(return_value=payload)
            return att

        att1 = _make_att("a.png", b"\x89PNG" + b"\x01" * 100)
        att2 = _make_att("b.png", b"\x89PNG" + b"\x02" * 100)
        att3 = _make_att("c.png", b"\x89PNG" + b"\x03" * 100)

        sent_message = MagicMock(spec=discord.WebhookMessage)
        sent_message.id = 9003

        webhook = MagicMock(spec=discord.Webhook)
        webhook.send = AsyncMock(return_value=sent_message)
        bot_user = SimpleNamespace(id=999999)

        with (
            patch.object(type(self.bot), "user", new=bot_user),
            patch.dict(
                ProxyCog.__init__.__globals__,
                {
                    "get_or_create_proxy_webhook": AsyncMock(return_value=webhook),
                    "send_audit_log": AsyncMock(),
                },
            ),
        ):
            await self.cog.media_proxy.callback(
                self.cog,
                interaction,
                file=att1,
                file2=att2,
                file3=att3,
                spoiler=True,
            )

        webhook.send.assert_awaited_once()
        sent_files = webhook.send.call_args.kwargs.get("files")
        self.assertIsNotNone(sent_files)
        self.assertEqual(len(sent_files), 3)
        for df in sent_files:
            self.assertTrue(df.spoiler)
            self.assertTrue(df.filename.startswith("SPOILER_"))

    async def test_media_proxy_rejects_single_file_over_limit(self) -> None:
        member = _make_member(47, [self.proxy_role_id])
        interaction = self._make_interaction(member, attach_files=True)

        att1 = MagicMock(spec=discord.Attachment)
        att1.filename = "a.png"
        att1.content_type = "image/png"
        att1.size = 6 * 1024 * 1024

        att2 = MagicMock(spec=discord.Attachment)
        att2.filename = "b.png"
        att2.content_type = "image/png"
        att2.size = 10 * 1024 * 1024 + 1

        await self.cog.media_proxy.callback(
            self.cog,
            interaction,
            file=att1,
            file2=att2,
        )

        interaction.followup.send.assert_awaited_once()
        self.assertIn("1ファイル最大 10MB", interaction.followup.send.call_args.args[0])

    async def test_media_proxy_rejects_blocked_extension_in_second_file(self) -> None:
        member = _make_member(48, [self.proxy_role_id])
        interaction = self._make_interaction(member, attach_files=True)

        att1 = MagicMock(spec=discord.Attachment)
        att1.filename = "a.png"
        att1.content_type = "image/png"
        att1.size = 128

        att2 = MagicMock(spec=discord.Attachment)
        att2.filename = "evil.zip"
        att2.content_type = "application/zip"
        att2.size = 128

        await self.cog.media_proxy.callback(
            self.cog,
            interaction,
            file=att1,
            file2=att2,
        )

        interaction.followup.send.assert_awaited_once()
        self.assertIn("圧縮ファイル", interaction.followup.send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
