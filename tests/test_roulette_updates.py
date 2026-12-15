"""ルーレット機能アップデート（最大5個残し・表示15件・💀削除・全候補ボタン・フッター）のテスト。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from yajubot.cogs.roulette import (
    RouletteCog,
    RouletteEliminationCountView,
    RouletteEliminationStepView,
    RouletteModeSelectView,
    build_export_file,
    build_roulette_embed,
    build_roulette_public_view,
)
from yajubot.storage import ProxyStorage, RouletteCandidateRecord, RouletteRecord


def _make_roulette(rid: int = 1, owner_id: int = 100, status: str = "open") -> RouletteRecord:
    return RouletteRecord(
        id=rid,
        guild_id=10,
        channel_id=20,
        message_id=30,
        owner_id=owner_id,
        title="テストルーレット",
        max_per_user=5,
        max_length=50,
        deadline_ts=int(time.time()) + 3600,
        description="テスト説明",
        status=status,
    )


def _make_candidates(count: int, roulette_id: int = 1) -> list[RouletteCandidateRecord]:
    return [
        RouletteCandidateRecord(
            id=i,
            roulette_id=roulette_id,
            user_id=1000 + i,
            text=f"候補{i}",
        )
        for i in range(1, count + 1)
    ]


class RouletteUpdatesTest(unittest.IsolatedAsyncioTestCase):
    def test_build_roulette_embed_limits_to_15_and_sets_footer(self) -> None:
        roulette = _make_roulette()
        candidates = _make_candidates(20)
        embed = build_roulette_embed(roulette, candidates)

        cand_field = next(f for f in embed.fields if f.name.startswith("現在の候補"))
        self.assertIn("`15.` 候補15", cand_field.value)
        self.assertNotIn("`16.` 候補16", cand_field.value)
        self.assertIn("...ほか 5 件", cand_field.value)
        self.assertEqual(
            embed.footer.text,
            "候補を削除するには「管理」から削除したい候補を選んでくれよな！拓也！",
        )

    async def test_public_view_has_list_all_button(self) -> None:
        view = build_roulette_public_view(42, is_open=False)
        try:
            buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
            custom_ids = [b.custom_id for b in buttons]
            self.assertEqual(
                custom_ids,
                ["roulette:add:42", "roulette:list:42", "roulette:manage:42"],
            )
            add_btn, list_btn, manage_btn = buttons
            self.assertTrue(add_btn.disabled)
            self.assertFalse(list_btn.disabled)
            self.assertEqual(list_btn.label, "全候補一覧")
            self.assertEqual(str(list_btn.emoji), "📋")
            self.assertFalse(manage_btn.disabled)
        finally:
            view.stop()

    async def test_handle_list_button_short_and_long(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = ProxyStorage(Path(tmpdir) / "roulette.db")
            bot = MagicMock()
            bot.storage = storage
            cog = RouletteCog(bot)

            r = storage.create_roulette(
                guild_id=10,
                channel_id=20,
                owner_id=100,
                title="テスト",
                max_per_user=10,
                max_length=50,
                deadline_ts=int(time.time()) + 3600,
                description="",
            )
            for i in range(1, 4):
                storage.add_roulette_candidate(r.id, 200 + i, f"案{i}")

            interaction = MagicMock()
            interaction.type = discord.InteractionType.component
            interaction.data = {"custom_id": f"roulette:list:{r.id}"}
            interaction.guild_id = 10
            interaction.user = MagicMock(id=999)
            interaction.response = MagicMock()
            interaction.response.send_message = AsyncMock()

            await cog._handle_roulette_buttons(interaction)
            interaction.response.send_message.assert_awaited_once()
            args, kwargs = interaction.response.send_message.call_args
            self.assertIn("全候補一覧（3件）", args[0])
            self.assertIn("1. 案1 (<@201>)", args[0])
            self.assertTrue(kwargs.get("ephemeral"))

            # 1900文字を超える場合はファイル添付
            for i in range(4, 90):
                storage.add_roulette_candidate(r.id, 200 + i, "あ" * 40)

            interaction2 = MagicMock()
            interaction2.type = discord.InteractionType.component
            interaction2.data = {"custom_id": f"roulette:list:{r.id}"}
            interaction2.guild_id = 10
            interaction2.user = MagicMock(id=999)
            interaction2.response = MagicMock()
            interaction2.response.send_message = AsyncMock()

            await cog._handle_roulette_buttons(interaction2)
            interaction2.response.send_message.assert_awaited_once()
            _, kwargs2 = interaction2.response.send_message.call_args
            self.assertIsInstance(kwargs2.get("file"), discord.File)
            self.assertTrue(kwargs2.get("ephemeral"))

    async def test_elimination_status_embed_has_no_skull_emoji(self) -> None:
        cog = MagicMock()
        cog._active_elim_views = set()
        roulette = _make_roulette(status="running_elimination")
        cands = _make_candidates(6)
        view = RouletteEliminationStepView(cog, roulette, cands[2:], step_count=2, winner_count=3)
        try:
            embed = view.build_status_embed(latest_eliminated=cands[:2])
            self.assertIn("最終 **3個** 残し", embed.description)
            elim_field = next(f for f in embed.fields if f.name == "今回の脱落者")
            self.assertNotIn("💀", elim_field.value)
            self.assertIn("候補1 (<@1001>)", elim_field.value)
            self.assertIn("候補2 (<@1002>)", elim_field.value)
        finally:
            view.stop()

    def test_build_export_file_single_and_multiple_winners(self) -> None:
        roulette = _make_roulette()
        cands = _make_candidates(5)

        f1 = build_export_file(roulette, cands, cands[0], "一発選抜")
        text1 = f1.fp.read().decode("utf-8")
        self.assertIn("当選候補: 候補1 (追加者ID: 1001)", text1)

        f3 = build_export_file(roulette, cands, cands[:3], "一発選抜（3個）")
        text3 = f3.fp.read().decode("utf-8")
        self.assertIn("当選候補 (3件):", text3)
        self.assertIn("1. 候補1 (追加者ID: 1001)", text3)
        self.assertIn("3. 候補3 (追加者ID: 1003)", text3)

    async def test_one_shot_selects_multiple_winners_and_validates_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = ProxyStorage(Path(tmpdir) / "roulette.db")
            bot = MagicMock()
            bot.storage = storage
            cog = RouletteCog(bot)
            cog.close_and_delete_roulette = AsyncMock()

            r = storage.create_roulette(
                guild_id=10,
                channel_id=20,
                owner_id=100,
                title="テスト",
                max_per_user=10,
                max_length=50,
                deadline_ts=int(time.time()) + 3600,
                description="",
            )
            for i in range(1, 5):
                storage.add_roulette_candidate(r.id, 200 + i, f"候補{i}")

            fake_channel = MagicMock(spec=discord.TextChannel)
            fake_channel.id = 20
            fake_channel.guild = MagicMock()
            fake_channel.guild.id = 10
            fake_member = MagicMock(spec=discord.Member)
            fake_member.id = 100
            fake_member.guild_permissions = discord.Permissions(administrator=False)
            fake_member.roles = []
            fake_channel.guild.get_member = MagicMock(return_value=fake_member)
            fake_channel.permissions_for = MagicMock(
                return_value=discord.Permissions(view_channel=True, send_messages=True)
            )
            fake_channel.send = AsyncMock()
            cog._resolve_channel = AsyncMock(return_value=fake_channel)

            # 候補4件で5個残そうとするとエラー & ロールバック
            view_fail = RouletteModeSelectView(cog, r.id)
            view_fail.winner_count = 5
            interaction_fail = MagicMock()
            interaction_fail.guild_id = 10
            interaction_fail.guild = fake_channel.guild
            interaction_fail.user = fake_member
            interaction_fail.response = MagicMock()
            interaction_fail.response.defer = AsyncMock()
            interaction_fail.edit_original_response = AsyncMock()

            await view_fail.one_shot.callback(interaction_fail)
            self.assertEqual(storage.get_roulette(r.id).status, "open")
            self.assertIn("5 個を選抜できません", interaction_fail.edit_original_response.call_args.kwargs["content"])
            fake_channel.send.assert_not_awaited()

            # 候補4件で3個残すと成功
            view_ok = RouletteModeSelectView(cog, r.id)
            view_ok.winner_count = 3
            interaction_ok = MagicMock()
            interaction_ok.guild_id = 10
            interaction_ok.guild = fake_channel.guild
            interaction_ok.user = fake_member
            interaction_ok.response = MagicMock()
            interaction_ok.response.defer = AsyncMock()
            interaction_ok.edit_original_response = AsyncMock()

            await view_ok.one_shot.callback(interaction_ok)
            fake_channel.send.assert_awaited_once()
            sent_embed = fake_channel.send.call_args.kwargs["embed"]
            self.assertIn("以下の **3件**", sent_embed.description)
            sent_view = fake_channel.send.call_args.kwargs["view"]
            self.assertEqual(len(sent_view.winner), 3)
            sent_view.stop()

    async def test_elimination_stops_at_winner_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = ProxyStorage(Path(tmpdir) / "roulette.db")
            bot = MagicMock()
            bot.storage = storage
            cog = RouletteCog(bot)
            cog._close_and_delete_roulette_locked = AsyncMock()

            r = storage.create_roulette(
                guild_id=10,
                channel_id=20,
                owner_id=100,
                title="テスト",
                max_per_user=10,
                max_length=50,
                deadline_ts=int(time.time()) + 3600,
                description="",
            )
            storage.set_roulette_status(r.id, "running_elimination")
            cands = [storage.add_roulette_candidate(r.id, 200 + i, f"候補{i}") for i in range(1, 7)]

            fake_channel = MagicMock(spec=discord.TextChannel)
            fake_channel.id = 20
            fake_channel.guild = MagicMock()
            fake_channel.guild.id = 10
            fake_member = MagicMock(spec=discord.Member)
            fake_member.id = 100
            fake_member.guild_permissions = discord.Permissions(administrator=False)
            fake_member.roles = []
            fake_channel.guild.get_member = MagicMock(return_value=fake_member)
            fake_channel.permissions_for = MagicMock(
                return_value=discord.Permissions(view_channel=True, send_messages=True)
            )
            fake_channel.send = AsyncMock(return_value=MagicMock(id=501))
            cog._resolve_channel = AsyncMock(return_value=fake_channel)

            # 6件から2個ずつ脱落させ、最終3個残す
            view1 = RouletteEliminationStepView(cog, r, cands, step_count=2, winner_count=3)
            msg1 = MagicMock(id=500)
            msg1.edit = AsyncMock()
            view1._message = msg1

            inter1 = MagicMock()
            inter1.guild_id = 10
            inter1.guild = fake_channel.guild
            inter1.channel = fake_channel
            inter1.user = fake_member
            inter1.message = msg1
            inter1.response = MagicMock()
            inter1.response.defer = AsyncMock()
            inter1.edit_original_response = AsyncMock()
            inter1.followup = MagicMock()
            inter1.followup.send = AsyncMock()

            await view1.next_step.callback(inter1)
            # 1回目: 6 -> 4件（まだ終了しない）
            self.assertEqual(len(view1.remaining), 4)
            fake_channel.send.assert_awaited_once()
            view2 = fake_channel.send.call_args.kwargs["view"]
            self.assertEqual(view2.winner_count, 3)
            self.assertEqual(len(view2.remaining), 4)

            # 2回目: 4 -> 3件（min(2, 4-3)=1件だけ脱落して終了！）
            inter2 = MagicMock()
            inter2.guild_id = 10
            inter2.guild = fake_channel.guild
            inter2.channel = fake_channel
            inter2.user = fake_member
            inter2.message = view2._message
            inter2.response = MagicMock()
            inter2.response.defer = AsyncMock()
            inter2.edit_original_response = AsyncMock()
            inter2.followup = MagicMock()
            inter2.followup.send = AsyncMock()

            await view2.next_step.callback(inter2)
            self.assertEqual(len(view2.remaining), 3)
            inter2.followup.send.assert_awaited_once()
            res_embed = inter2.followup.send.call_args.kwargs["embed"]
            res_view = inter2.followup.send.call_args.kwargs["view"]
            self.assertIn("以下の **3件**", res_embed.description)
            self.assertEqual(len(res_view.winner), 3)
            cog._close_and_delete_roulette_locked.assert_awaited_once_with(r.id)
            res_view.stop()


if __name__ == "__main__":
    unittest.main()
