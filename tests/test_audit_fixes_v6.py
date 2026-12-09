"""Round 1 (v6) セキュリティ・整合性監査修正の回帰テスト。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord

from yajubot.bot import YajuBot
from yajubot.cogs.admin import _check_role_hierarchy
from yajubot.cogs.roles import grant_role_safely
from yajubot.cogs.shinkei import DIFFICULTIES, create_shinkei_game
from yajubot.cogs.stage_request import StageRequestCog, StageRequestView
from yajubot.cogs.tadocoin import (
    TatsuApiError,
    TatsuMigrateConfirmView,
)
from yajubot.config import BotConfig
from yajubot.storage import ProxyStorage, is_user_allowed_in_guild
from yajubot.translator import GoogleUnofficialTranslator, MyMemoryTranslator


class AuditFixesV6Test(unittest.IsolatedAsyncioTestCase):
    def _make_storage(self, tmpdir: str) -> ProxyStorage:
        return ProxyStorage(Path(tmpdir) / "test_v6.db")

    def test_storage_fail_closed_and_prefix_validation_and_escrow_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            storage = self._make_storage(tmpdir)
            try:
                storage.add_tadocoin(1, 10, 500)

                # settle_game_escrows rejects prefix without trailing colon
                with self.assertRaises(ValueError):
                    storage.settle_game_escrows("poker:1", [])

                # try_spend_and_upsert_escrow_status distinguishes pending_escrow vs insufficient
                status, bal = storage.try_spend_and_upsert_escrow_status(
                    1,
                    10,
                    100,
                    "subbuy:1:10:99:tok1",
                    "sub_purchase",
                    reject_if_pending_role_id=99,
                )
                self.assertEqual(status, "ok")
                self.assertEqual(bal, 400)

                status2, _ = storage.try_spend_and_upsert_escrow_status(
                    1,
                    10,
                    100,
                    "subbuy:1:10:99:tok2",
                    "sub_purchase",
                    reject_if_pending_role_id=99,
                )
                self.assertEqual(status2, "pending_escrow")

                status3, _ = storage.try_spend_and_upsert_escrow_status(
                    1,
                    10,
                    9999,
                    "subbuy:1:10:100:tok1",
                    "sub_purchase",
                    reject_if_pending_role_id=100,
                )
                self.assertEqual(status3, "insufficient")

                # Leaderboard limit clamping does not crash on negative / huge limits
                lb = storage.get_tadocoin_leaderboard(1, limit=0)
                self.assertEqual(len(lb), 1)
                lb_huge = storage.get_tadocoin_leaderboard(1, limit=999999)
                self.assertEqual(len(lb_huge), 1)
            finally:
                storage.close()

            # Closed storage fails closed on is_user_allowed_in_guild and unsubscribe_user_role
            member = MagicMock(spec=discord.Member)
            member.id = 10
            member.guild_permissions = discord.Permissions.none()
            self.assertFalse(is_user_allowed_in_guild(member, storage, 1))
            self.assertFalse(storage.unsubscribe_user_role(1, 10, 99))
            status_closed, _ = storage.try_spend_and_upsert_escrow_status(
                1, 10, 10, "sub_role:1:10:101:tok1", "sub_role"
            )
            self.assertEqual(status_closed, "closed")

    async def test_tatsu_sentinel_catches_external_spend_during_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = YajuBot(
                BotConfig(token="dummy", tatsu_api_key="secret"),
                storage=ProxyStorage(Path(tmpdir) / "tatsu.db"),
            )
            try:
                guild = MagicMock(spec=discord.Guild)
                guild.id = 100
                member = MagicMock(spec=discord.Member)
                member.id = 42
                member.roles = []
                member.guild_permissions = discord.Permissions.none()

                # External spend drains balance to 0 during 999pt sentinel PATCH (expected_min_after=1)
                view = TatsuMigrateConfirmView(bot, 100, 42)
                with (
                    patch(
                        "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                        new=AsyncMock(return_value=1000),
                    ),
                    patch(
                        "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                        new=AsyncMock(return_value=0),
                    ),
                ):
                    inter = MagicMock(spec=discord.Interaction)
                    inter.guild = guild
                    inter.user = member
                    inter.response = MagicMock()
                    inter.response.defer = AsyncMock()
                    inter.edit_original_response = AsyncMock()
                    inter.followup = MagicMock()
                    inter.followup.send = AsyncMock()
                    await view.confirm_button.callback(inter)

                    self.assertEqual(bot.storage.get_tadocoin_balance(100, 42), 0)
                    self.assertFalse(bot.storage.has_tatsu_migrated(100, 42))

                # Transport error followed by checked_points == 0 when expected_min_after == 1 -> must NOT credit
                view2 = TatsuMigrateConfirmView(bot, 100, 43)
                member2 = MagicMock(spec=discord.Member)
                member2.id = 43
                member2.roles = []
                member2.guild_permissions = discord.Permissions.none()
                with (
                    patch(
                        "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                        new=AsyncMock(side_effect=[1000, 0]),
                    ),
                    patch(
                        "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                        new=AsyncMock(
                            side_effect=TatsuApiError("timeout", is_transport_error=True)
                        ),
                    ),
                ):
                    inter2 = MagicMock(spec=discord.Interaction)
                    inter2.guild = guild
                    inter2.user = member2
                    inter2.response = MagicMock()
                    inter2.response.defer = AsyncMock()
                    inter2.edit_original_response = AsyncMock()
                    inter2.followup = MagicMock()
                    inter2.followup.send = AsyncMock()
                    await view2.confirm_button.callback(inter2)

                    self.assertEqual(bot.storage.get_tadocoin_balance(100, 43), 0)
                    self.assertFalse(bot.storage.has_tatsu_migrated(100, 43))
            finally:
                await bot.close()

    async def test_grant_role_safely_defensive_rollback_on_transport_error(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        role = MagicMock(spec=discord.Role)
        role.id = 555

        member = MagicMock(spec=discord.Member)
        member.id = 77
        member.roles = []
        member.add_roles = AsyncMock(side_effect=TimeoutError("timeout"))

        checked_member = MagicMock(spec=discord.Member)
        checked_member.id = 77
        checked_member.roles = []
        checked_member.remove_roles = AsyncMock()
        guild.fetch_member = AsyncMock(return_value=checked_member)

        with patch("yajubot.cogs.roles.asyncio.sleep", new=AsyncMock()):
            status, _ = await grant_role_safely(
                guild, member, role, reason="test", already_had_role=False
            )
        self.assertEqual(status, "not_granted")
        checked_member.remove_roles.assert_awaited_once()

        # If defensive remove_roles also fails, return "uncertain"
        checked_member.remove_roles = AsyncMock(side_effect=TimeoutError("remove timeout"))
        with patch("yajubot.cogs.roles.asyncio.sleep", new=AsyncMock()):
            status2, _ = await grant_role_safely(
                guild, member, role, reason="test", already_had_role=False
            )
        self.assertEqual(status2, "uncertain")

    def test_admin_check_role_hierarchy_fail_closed(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        guild.owner_id = 999
        guild.me = None
        role = MagicMock(spec=discord.Role)
        role.id = 10
        role.name = "VIP"
        role.is_default.return_value = False
        role.managed = False

        # Non-Member user (not guild owner) must fail closed
        user = MagicMock(spec=discord.User)
        user.id = 123
        err = _check_role_hierarchy(guild, user, role, check_bot_hierarchy=False)
        self.assertIsNotNone(err)

        # Missing bot_member with check_bot_hierarchy=True must fail closed
        owner_member = MagicMock(spec=discord.Member)
        owner_member.id = 999
        err2 = _check_role_hierarchy(guild, owner_member, role, check_bot_hierarchy=True)
        self.assertIsNotNone(err2)

    def test_shinkei_turn_shuffle_triggered_on_forfeit(self) -> None:
        hard_spec = next(d for d in DIFFICULTIES.values() if d.forced_shuffle_interval > 0)
        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.emojis = []
        for i in range(1, 15):
            em = MagicMock()
            em.id = i
            em.name = f"e{i}"
            em.available = True
            em.animated = False
            guild.emojis.append(em)
        game = create_shinkei_game(guild, hard_spec, [10, 20])
        # Advance moves to just before shuffle threshold and pick first card
        game.moves = hard_spec.forced_shuffle_interval - 1
        game.first_pick = 0
        game.forfeit_player(10)
        self.assertEqual(game.moves, hard_spec.forced_shuffle_interval)
        self.assertIsNone(game.first_pick)

    async def test_stage_request_does_not_overwrite_terminal_none_with_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = YajuBot(
                BotConfig(token="dummy"),
                storage=ProxyStorage(Path(tmpdir) / "stage.db"),
            )
            try:
                cog = StageRequestCog(bot)
                channel = MagicMock(spec=discord.StageChannel)
                channel.id = 300
                sent_msg = MagicMock(spec=discord.Message)
                sent_msg.edit = AsyncMock()

                async def fake_send(*args, **kwargs):
                    view: StageRequestView = kwargs["view"]
                    # Simulate approve/reject button setting _handled=True without _terminal_status
                    view._handled = True
                    view.stop()
                    return sent_msg

                channel.send = AsyncMock(side_effect=fake_send)
                await cog.send_speaker_request(
                    channel=channel,
                    guild_id=1,
                    requester_id=2,
                    mention=False,
                    reason="test",
                )
                # Must NOT overwrite with "失効"
                sent_msg.edit.assert_not_called()
            finally:
                await bot.close()

    async def test_translator_disables_redirects_and_reads_bounded_chunks(self) -> None:
        class FakeResp:
            status = 200
            headers: dict[str, str] = {}

            def __init__(self) -> None:
                self.content = MagicMock(spec=aiohttp.StreamReader)
                self.content.read = AsyncMock(
                    side_effect=[
                        b'{"responseStatus": 200, "responseData": {"translatedText": "hello"}}',
                        b"",
                    ]
                )

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        fake_session = MagicMock()
        fake_session.get = MagicMock(return_value=FakeResp())
        translator = MyMemoryTranslator(lambda: fake_session)
        out = await translator.translate("こんにちは", "ja", "en")
        self.assertEqual(out, "hello")
        self.assertEqual(fake_session.get.call_args.kwargs.get("allow_redirects"), False)

        class FakeGoogleResp:
            status = 200
            headers: dict[str, str] = {}

            def __init__(self) -> None:
                self.content = MagicMock(spec=aiohttp.StreamReader)
                self.content.read = AsyncMock(side_effect=[b'[[["world"]]]', b""])

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        fake_session2 = MagicMock()
        fake_session2.post = MagicMock(return_value=FakeGoogleResp())
        g_translator = GoogleUnofficialTranslator(lambda: fake_session2)
        out2 = await g_translator.translate("世界", "ja", "en")
        self.assertEqual(out2, "world")
        self.assertEqual(fake_session2.post.call_args.kwargs.get("allow_redirects"), False)


    async def test_roulette_deadline_watcher_does_not_deadlock(self) -> None:
        from yajubot.cogs.roulette import RouletteCog

        with tempfile.TemporaryDirectory() as tmpdir:
            bot = YajuBot(
                BotConfig(token="dummy"),
                storage=ProxyStorage(Path(tmpdir) / "roulette.db"),
            )
            try:
                cog = RouletteCog(bot)
                # Create an expired open roulette
                rid = bot.storage.create_roulette(
                    guild_id=1,
                    channel_id=10,
                    owner_id=30,
                    title="test",
                    max_per_user=1,
                    max_length=50,
                    deadline_ts=1,
                    description="",
                )
                bot.storage.set_roulette_message_id(rid.id, 20)
                channel = MagicMock(spec=discord.TextChannel)
                channel.id = 10
                partial_msg = MagicMock()
                partial_msg.edit = AsyncMock()
                channel.get_partial_message = MagicMock(return_value=partial_msg)
                channel.send = AsyncMock()
                cog._resolve_channel = AsyncMock(return_value=channel)

                # Must complete well within 2 seconds (no self-deadlock on _get_roulette_lock)
                import asyncio
                await asyncio.wait_for(cog._deadline_watcher.coro(cog), timeout=2.0)
                rec = bot.storage.get_roulette(rid.id)
                self.assertIsNotNone(rec)
                self.assertEqual(rec.status, "waiting_start")
                partial_msg.edit.assert_awaited_once()
                channel.send.assert_awaited_once()
            finally:
                await bot.close()

    async def test_tatsu_partial_reduction_on_transport_error_is_uncertain(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot = YajuBot(
                BotConfig(token="dummy", tatsu_api_key="secret"),
                storage=ProxyStorage(Path(tmpdir) / "tatsu_partial.db"),
            )
            try:
                guild = MagicMock(spec=discord.Guild)
                guild.id = 100
                member = MagicMock(spec=discord.Member)
                member.id = 44
                member.roles = []
                member.guild_permissions = discord.Permissions.none()

                # 10,000pt -> chunk=9,999, transport error, checked_points=5,000 (external spend) -> must NOT credit
                view = TatsuMigrateConfirmView(bot, 100, 44)
                with (
                    patch(
                        "yajubot.cogs.tadocoin.fetch_tatsu_guild_points",
                        new=AsyncMock(side_effect=[10_000, 5_000]),
                    ),
                    patch(
                        "yajubot.cogs.tadocoin.deduct_tatsu_guild_points",
                        new=AsyncMock(
                            side_effect=TatsuApiError("timeout", is_transport_error=True)
                        ),
                    ),
                ):
                    inter = MagicMock(spec=discord.Interaction)
                    inter.guild = guild
                    inter.user = member
                    inter.response = MagicMock()
                    inter.response.defer = AsyncMock()
                    inter.edit_original_response = AsyncMock()
                    inter.followup = MagicMock()
                    inter.followup.send = AsyncMock()
                    await view.confirm_button.callback(inter)

                    self.assertEqual(bot.storage.get_tadocoin_balance(100, 44), 0)
                    self.assertFalse(bot.storage.has_tatsu_migrated(100, 44))
            finally:
                await bot.close()



    async def test_sub_billing_does_not_charge_early_when_orphan_plan_restored_during_fetch(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        import tempfile
        import time
        from yajubot.storage import ProxyStorage
        from yajubot.cogs.tadocoin import process_sub_role_billing

        with tempfile.TemporaryDirectory() as td:
            storage = ProxyStorage(Path(td) / "test.db")
            try:
                gid, uid, rid = 10, 20, 30
                future_ts = int(time.time()) + 3600 * 24 * 5
                storage.add_tadocoin(gid, uid, 500)
                storage.subscribe_user_role(gid, uid, rid, future_ts)

                role = MagicMock()
                role.id = rid
                role.name = "VIP"
                role.managed = False
                role.is_default.return_value = False
                role.permissions = discord.Permissions.none()
                role.__ge__ = lambda s, o: False

                member = MagicMock()
                member.id = uid
                member.roles = [role]
                member.remove_roles = AsyncMock()

                async def _fetch_member(_uid):
                    storage.set_sub_role_plan(gid, rid, 100)
                    return member

                guild = MagicMock()
                guild.id = gid
                guild.unavailable = False
                guild.channels = []
                guild.me = SimpleNamespace(
                    guild_permissions=discord.Permissions(manage_roles=True),
                    top_role=SimpleNamespace(position=99),
                )
                guild.get_role = MagicMock(return_value=role)
                guild.fetch_member = AsyncMock(side_effect=_fetch_member)

                bot = MagicMock()
                bot.storage = storage
                bot.get_guild = MagicMock(return_value=guild)

                renewed, revoked, skipped = await process_sub_role_billing(bot, force=False)
                self.assertEqual((renewed, revoked, skipped), (0, 0, 0))
                self.assertEqual(storage.get_tadocoin_balance(gid, uid), 500)
                member.remove_roles.assert_not_awaited()
            finally:
                storage.close()

    async def test_inspect_self_role_detects_non_view_channel_overwrites(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from yajubot.cogs.roles import inspect_self_role

        role = MagicMock()
        role.id = 55
        role.name = "InviteRole"
        role.managed = False
        role.is_default.return_value = False
        role.permissions = discord.Permissions.none()

        ow = discord.PermissionOverwrite(create_instant_invite=True, send_messages=True)
        ch = SimpleNamespace(id=1, name="secret", overwrites={role: ow})
        guild = SimpleNamespace(channels=[ch])

        res = inspect_self_role(role, guild=guild)
        self.assertFalse(res.is_blocked)
        self.assertTrue(res.requires_confirmation)
        self.assertTrue(any("create_instant_invite" in w for w in res.warning_permissions))
        self.assertTrue(any("send_messages" in w for w in res.warning_permissions))

    async def test_escrow_recovery_aborts_on_storage_reset_epoch_change(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        import tempfile
        from yajubot.storage import ProxyStorage
        from yajubot.bot import YajuBot

        with tempfile.TemporaryDirectory() as td:
            storage = ProxyStorage(Path(td) / "test.db")
            try:
                gid, uid, rid = 11, 22, 33
                storage.add_tadocoin(gid, uid, 500)
                escrow_id = f"rolebuy:{gid}:{uid}:{rid}:abcdef123456"
                ok, _ = storage.try_spend_and_upsert_escrow(gid, uid, 100, escrow_id, "role_purchase")
                self.assertTrue(ok)

                role = MagicMock()
                role.id = rid
                role.name = "Color"
                role.managed = False
                role.is_default.return_value = False
                role.permissions = discord.Permissions.none()

                member = MagicMock()
                member.id = uid
                member.roles = [role]
                member.remove_roles = AsyncMock()

                bot = MagicMock(spec=YajuBot)
                bot.storage = storage
                bot._closing = False
                bot._resetting_storage = False
                bot._storage_reset_epoch = 1

                async def _fetch_member(_uid):
                    storage.reset_all_data()
                    bot._storage_reset_epoch = 2
                    return member

                guild = MagicMock()
                guild.id = gid
                guild.unavailable = False
                guild.channels = []
                guild.get_role = MagicMock(return_value=role)
                guild.fetch_member = AsyncMock(side_effect=_fetch_member)
                bot.get_guild = MagicMock(return_value=guild)

                res = await YajuBot.recover_pending_role_purchase_escrows(bot, min_age_seconds=0)
                self.assertEqual(res, (0, 0, 0))
                member.remove_roles.assert_not_awaited()
            finally:
                storage.close()

    async def test_othello_and_poker_lobby_have_edit_lock_and_render_seq(self) -> None:
        from unittest.mock import MagicMock
        import tempfile
        from yajubot.storage import ProxyStorage
        from yajubot.cogs.othello import OthelloLobbyView
        from yajubot.cogs.poker import PokerLobbyView

        with tempfile.TemporaryDirectory() as td:
            storage = ProxyStorage(Path(td) / "test.db")
            try:
                bot = MagicMock()
                bot.storage = storage
                o_lobby = OthelloLobbyView(bot, guild_id=1, host_id=100, bet=0)
                p_lobby = PokerLobbyView(bot, guild_id=1, host_id=100, buy_in=0, small_blind=10)
                self.assertEqual(o_lobby._render_seq, 0)
                self.assertEqual(p_lobby._render_seq, 0)
                self.assertTrue(hasattr(o_lobby, "_edit_lock"))
                self.assertTrue(hasattr(p_lobby, "_edit_lock"))
                o_lobby.stop()
                p_lobby.stop()
            finally:
                storage.close()


    async def test_shinkei_lobby_start_button_end_to_end_and_abort(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        from yajubot.cogs.shinkei import (
            DIFFICULTIES,
            ShinkeiBoardView,
            ShinkeiLobbyView,
        )

        # 1) Normal start succeeds without AttributeError and initializes _last_synced_seq
        guild = MagicMock()
        guild.id = 100
        guild.emojis = [
            SimpleNamespace(id=i, name=f"e{i}", animated=False, available=True)
            for i in range(1, 20)
        ]
        for em in guild.emojis:
            em.__str__ = lambda self=em: f"<:{self.name}:{self.id}>"

        host = MagicMock()
        host.id = 1
        host.display_name = "Host"
        p2 = MagicMock()
        p2.id = 2
        p2.display_name = "P2"

        diff = DIFFICULTIES["easy"]
        lobby = ShinkeiLobbyView(host_id=host.id, difficulty=diff)
        lobby.players = [(host.id, host.display_name), (p2.id, p2.display_name)]

        captured = {}
        interaction = MagicMock()
        interaction.user = host
        interaction.guild = guild
        interaction.guild_id = guild.id
        interaction.client = MagicMock()
        interaction.message = MagicMock()
        interaction.message.edit = AsyncMock()
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        async def _edit_orig(**kwargs):
            captured.update(kwargs)

        interaction.edit_original_response = AsyncMock(side_effect=_edit_orig)

        await lobby.start_button.callback(interaction)
        board = captured.get("view")
        self.assertIsInstance(board, ShinkeiBoardView)
        self.assertGreaterEqual(board._last_synced_seq, 1)
        self.assertFalse(board.game.is_aborted)
        board.stop()

        # 2) Timeout during edit_original_response cleanly aborts and stops board
        lobby2 = ShinkeiLobbyView(host_id=host.id, difficulty=diff)
        lobby2.players = [(host.id, host.display_name), (p2.id, p2.display_name)]
        interaction2 = MagicMock()
        interaction2.user = host
        interaction2.guild = guild
        interaction2.guild_id = guild.id
        interaction2.client = MagicMock()
        interaction2.message = MagicMock()
        interaction2.message.edit = AsyncMock()
        interaction2.response = MagicMock()
        interaction2.response.defer = AsyncMock()
        interaction2.followup = MagicMock()
        interaction2.followup.send = AsyncMock()
        interaction2.edit_original_response = AsyncMock(side_effect=TimeoutError("discord timeout"))

        await lobby2.start_button.callback(interaction2)
        interaction2.followup.send.assert_awaited_once()
        interaction2.message.edit.assert_awaited_once()

    async def test_self_role_price_modal_requires_confirmation_on_warning_role(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        import tempfile
        from yajubot.storage import ProxyStorage
        from yajubot.cogs.admin import SelfRolePriceConfirmView, SelfRolePriceModal

        with tempfile.TemporaryDirectory() as td:
            storage = ProxyStorage(Path(td) / "test.db")
            try:
                gid, rid = 50, 500
                storage.set_self_assignable_roles(gid, [rid])

                class _ComparableRole:
                    def __init__(self, role_id: int, name: str, pos: int) -> None:
                        self.id = role_id
                        self.name = name
                        self.mention = f"<@&{role_id}>"
                        self.managed = False
                        self.position = pos
                        self.permissions = discord.Permissions.none()

                    def is_default(self) -> bool:
                        return False

                    def __ge__(self, other: object) -> bool:
                        return self.position >= getattr(other, "position", 0)

                    def __gt__(self, other: object) -> bool:
                        return self.position > getattr(other, "position", 0)

                    def __lt__(self, other: object) -> bool:
                        return self.position < getattr(other, "position", 0)

                    def __hash__(self) -> int:
                        return hash(self.id)

                    def __eq__(self, other: object) -> bool:
                        return isinstance(other, _ComparableRole) and self.id == other.id

                role = _ComparableRole(rid, "SecretRoom", 5)
                ow = discord.PermissionOverwrite(view_channel=True)
                ch = SimpleNamespace(id=1, name="vip", overwrites={role: ow})

                bot_member = MagicMock()
                bot_member.top_role = _ComparableRole(10, "BotTop", 50)
                bot_member.guild_permissions = discord.Permissions(manage_roles=True)

                admin_user = MagicMock(spec=discord.Member)
                admin_user.id = 999
                admin_user.top_role = _ComparableRole(11, "AdminTop", 100)
                admin_user.guild_permissions = discord.Permissions(administrator=True)
                admin_user.roles = []

                guild = MagicMock()
                guild.id = gid
                guild.owner_id = 999
                guild.me = bot_member
                guild.channels = [ch]
                guild.get_role = MagicMock(return_value=role)
                guild.fetch_member = AsyncMock(return_value=bot_member)

                bot = MagicMock()
                bot.storage = storage
                bot.user = SimpleNamespace(id=1)

                parent_view = MagicMock()
                parent_view.is_finished.return_value = False
                parent_view._transitioning = False
                parent_view.page = 0

                modal = SelfRolePriceModal(bot, gid, role, parent_view)
                modal.price_input._value = "1000"

                sent_kwargs = {}
                interaction = MagicMock()
                interaction.user = admin_user
                interaction.guild = guild
                interaction.response = MagicMock()
                interaction.response.defer = AsyncMock()
                interaction.response.send_message = AsyncMock()
                interaction.followup = MagicMock()

                async def _followup_send(*args, **kwargs):
                    sent_kwargs.update(kwargs)

                interaction.followup.send = AsyncMock(side_effect=_followup_send)
                interaction.edit_original_response = AsyncMock()

                await modal.on_submit(interaction)
                # Must NOT immediately set price; must present SelfRolePriceConfirmView
                self.assertEqual(storage.get_self_role_purchase_prices(gid).get(rid, 0), 0)
                confirm_view = sent_kwargs.get("view")
                self.assertIsInstance(confirm_view, SelfRolePriceConfirmView)

                # Confirming persists the price
                confirm_inter = MagicMock()
                confirm_inter.user = admin_user
                confirm_inter.guild = guild
                confirm_inter.response = MagicMock()
                confirm_inter.response.defer = AsyncMock()
                confirm_inter.followup = MagicMock()
                confirm_inter.followup.send = AsyncMock()
                confirm_inter.edit_original_response = AsyncMock()

                await confirm_view.confirm_button.callback(confirm_inter)
                self.assertEqual(storage.get_self_role_purchase_prices(gid).get(rid, 0), 1000)
            finally:
                storage.close()

    async def test_sub_purchase_recovery_refunds_already_purchased_one_time_role(self) -> None:
        from unittest.mock import AsyncMock, MagicMock
        import tempfile
        from yajubot.storage import ProxyStorage
        from yajubot.bot import YajuBot

        with tempfile.TemporaryDirectory() as td:
            storage = ProxyStorage(Path(td) / "test.db")
            try:
                gid, uid, rid = 77, 88, 99
                storage.add_tadocoin(gid, uid, 500)
                storage.complete_one_time_role_purchase(gid, uid, rid, price_paid=100)
                escrow_id = f"subbuy:{gid}:{uid}:{rid}:abcdef123456"
                ok, _ = storage.try_spend_and_upsert_escrow(gid, uid, 200, escrow_id, "sub_purchase")
                self.assertTrue(ok)

                role = MagicMock()
                role.id = rid
                role.name = "OwnedRole"
                role.managed = False
                role.is_default.return_value = False
                role.permissions = discord.Permissions.none()

                member = MagicMock()
                member.id = uid
                member.roles = [role]
                member.remove_roles = AsyncMock()

                guild = MagicMock()
                guild.id = gid
                guild.unavailable = False
                guild.channels = []
                guild.get_role = MagicMock(return_value=role)
                guild.fetch_member = AsyncMock(return_value=member)

                bot = MagicMock(spec=YajuBot)
                bot.storage = storage
                bot._closing = False
                bot._resetting_storage = False
                bot._storage_reset_epoch = 0
                bot.get_guild = MagicMock(return_value=guild)

                completed, refunded, pending = await YajuBot.recover_pending_role_purchase_escrows(
                    bot, min_age_seconds=0
                )
                self.assertEqual((completed, refunded, pending), (0, 1, 0))
                self.assertEqual(storage.get_tadocoin_balance(gid, uid), 500)
                self.assertNotIn(rid, storage.get_user_subscriptions(gid, uid))
            finally:
                storage.close()

if __name__ == "__main__":
    unittest.main()
