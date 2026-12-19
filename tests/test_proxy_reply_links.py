"""プロキシ返信ヘッダーにおけるメッセージリンク・Markdownリンク無害化の回帰テスト。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord

from yajubot.cogs.proxy import (
    REPLY1_EMOJI,
    REPLY2_EMOJI,
    REPLY_HEADER_PATTERN,
    format_reply_header,
)


def _make_message(
    content: str,
    *,
    jump_url: str = "https://discord.com/channels/1/2/3",
    mention: str = "@先輩",
) -> MagicMock:
    msg = MagicMock(spec=discord.Message)
    msg.author = SimpleNamespace(mention=mention, display_name="先輩")
    msg.attachments = []
    msg.embeds = []
    msg.components = []
    msg.webhook_id = None
    msg.channel = SimpleNamespace(id=2, parent_id=None)
    msg.content = content
    msg.clean_content = content
    msg.jump_url = jump_url
    return msg


class ProxyReplyLinksTest(unittest.TestCase):
    def test_raw_discord_message_link_replaced(self) -> None:
        cases = [
            "https://discord.com/channels/111111111111111111/222222222222222222/333333333333333333",
            "https://ptb.discord.com/channels/111/222/333",
            "https://canary.discord.com/channels/111/222/333",
            "https://discordapp.com/channels/111/222/333",
            "https://discord.com/channels/@me/222/333",
            "<https://discord.com/channels/111/222/333>",
        ]
        for url in cases:
            with self.subTest(url=url):
                hdr = format_reply_header(_make_message(url))
                self.assertEqual(
                    hdr,
                    f"{REPLY1_EMOJI}{REPLY2_EMOJI}@先輩 :[メッセージリンク](https://discord.com/channels/1/2/3)",
                )
                self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))

    def test_message_link_with_surrounding_text(self) -> None:
        msg = _make_message("これ見て https://discord.com/channels/111/222/333 すごい")
        hdr = format_reply_header(msg)
        self.assertEqual(
            hdr,
            f"{REPLY1_EMOJI}{REPLY2_EMOJI}@先輩 :[これ見て メッセージリンク すごい](https://discord.com/channels/1/2/3)",
        )
        self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))

    def test_markdown_link_keeps_only_label(self) -> None:
        cases = [
            (
                "[前の発言](https://discord.com/channels/111111111111111111/222222222222222222/333333333333333333)",
                "前の発言",
            ),
            (
                "[ここ](<https://example.com/very/long/path/that/exceeds/thirty/five/chars>)",
                "ここ",
            ),
            (
                '[Wiki](https://en.wikipedia.org/wiki/Foo_(bar) "title")',
                "Wiki",
            ),
            (
                "これ [リンク文字](https://discord.com/channels/111/222/333) だよ",
                "これ リンク文字 だよ",
            ),
        ]
        for raw, expected_label in cases:
            with self.subTest(raw=raw):
                hdr = format_reply_header(_make_message(raw))
                self.assertEqual(
                    hdr,
                    f"{REPLY1_EMOJI}{REPLY2_EMOJI}@先輩 :[{expected_label}](https://discord.com/channels/1/2/3)",
                )
                self.assertNotIn("http://", hdr.split("](https://discord.com/channels/1/2/3)")[0])
                self.assertNotIn("https://", hdr.split("](https://discord.com/channels/1/2/3)")[0])
                self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))

    def test_markdown_link_edge_cases(self) -> None:
        cases = [
            ("[](https://discord.com/channels/111/222/333)", "メッセージリンク"),
            ("[](https://example.com/page)", "リンク"),
            ("[https://discord.com/channels/111/222/333](https://example.com)", "メッセージリンク"),
            ("https://example.com/foo/bar", "リンク"),
            ("<https://example.com/foo/bar>", "リンク"),
        ]
        for raw, expected_label in cases:
            with self.subTest(raw=raw):
                hdr = format_reply_header(_make_message(raw))
                self.assertEqual(
                    hdr,
                    f"{REPLY1_EMOJI}{REPLY2_EMOJI}@先輩 :[{expected_label}](https://discord.com/channels/1/2/3)",
                )
                self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))

    def test_non_url_brackets_still_escaped(self) -> None:
        hdr = format_reply_header(_make_message("[メモ](仮)"))
        self.assertEqual(
            hdr,
            rf"{REPLY1_EMOJI}{REPLY2_EMOJI}@先輩 :[\[メモ\](仮)](https://discord.com/channels/1/2/3)",
        )
        self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))

    def test_trailing_backslash_still_escaped(self) -> None:
        hdr = format_reply_header(_make_message("hello\\"))
        self.assertIsNotNone(REPLY_HEADER_PATTERN.match(hdr))


if __name__ == "__main__":
    unittest.main()
