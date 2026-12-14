from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from kira.cogs.profile import ProfileEditModal
from kira.cogs.setup import EmbedBuilderModal
from kira.cogs.tickets import (
    DivisionTicketControlView,
    DivisionTicketOpenView,
    TicketCloseView,
    TicketOpenView,
    _close_ticket_channel,
    _closing_channels,
    _evaluating_channels,
)


def _make_interaction(*, is_done: bool = False) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=is_done)
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    interaction.message = None
    return interaction


class TestTicketViewsAndModals(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        _closing_channels.clear()
        _evaluating_channels.clear()

    async def test_all_ticket_views_override_on_error(self) -> None:
        for view_cls in (
            TicketCloseView,
            DivisionTicketControlView,
            TicketOpenView,
            DivisionTicketOpenView,
        ):
            view = view_cls()
            inter = _make_interaction(is_done=True)
            await view.on_error(inter, RuntimeError("boom"), MagicMock())
            inter.followup.send.assert_awaited_once()
            self.assertTrue(inter.followup.send.await_args.kwargs["ephemeral"])

            inter2 = _make_interaction(is_done=False)
            await view.on_error(inter2, RuntimeError("boom"), MagicMock())
            inter2.response.send_message.assert_awaited_once()
            self.assertTrue(inter2.response.send_message.await_args.kwargs["ephemeral"])

    async def test_close_ticket_defers_before_staff_db_check(self) -> None:
        order: list[str] = []

        interaction = _make_interaction()
        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 55
        channel.topic = "ticket · user_id:100"
        member = MagicMock(spec=discord.Member)
        member.id = 200  # Not the owner, so staff check runs

        interaction.guild = guild
        interaction.channel = channel
        interaction.user = member
        interaction.client = MagicMock()
        interaction.client.db = MagicMock()

        async def _fake_defer() -> None:
            order.append("defer")

        async def _fake_is_staff(*_args: object, **_kwargs: object) -> bool:
            order.append("is_staff")
            return False

        interaction.response.defer = AsyncMock(side_effect=_fake_defer)

        with patch("kira.cogs.tickets.is_staff_member", side_effect=_fake_is_staff):
            await _close_ticket_channel(interaction)

        self.assertEqual(order, ["defer", "is_staff"])
        interaction.followup.send.assert_awaited_once()
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])

    async def test_division_evaluate_defers_before_staff_and_role_calls(self) -> None:
        order: list[str] = []

        interaction = _make_interaction()
        guild = MagicMock(spec=discord.Guild)
        guild.id = 1
        guild.name = "Guild"
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 77
        channel.name = "teste-aprendiz"
        channel.topic = "divisao:aprendiz · user_id:100"
        evaluator = MagicMock(spec=discord.Member)
        evaluator.id = 200
        evaluator.mention = "<@200>"

        interaction.guild = guild
        interaction.channel = channel
        interaction.user = evaluator
        interaction.client = MagicMock()
        interaction.client.db = MagicMock()
        interaction.client.db.get_guild_config = AsyncMock(return_value=None)
        guild.get_member.return_value = None
        guild.fetch_member = AsyncMock(return_value=None)

        async def _fake_defer() -> None:
            order.append("defer")

        async def _fake_is_staff(*_args: object, **_kwargs: object) -> bool:
            order.append("is_staff")
            return True

        interaction.response.defer = AsyncMock(side_effect=_fake_defer)

        view = DivisionTicketControlView()
        with (
            patch("kira.cogs.tickets.is_staff_member", side_effect=_fake_is_staff),
            patch("kira.cogs.tickets.send_log", new=AsyncMock()),
        ):
            await view._evaluate(interaction, approved=False)

        self.assertEqual(order, ["defer", "is_staff"])
        interaction.followup.send.assert_awaited_once()

    async def test_profile_edit_modal_defers_before_db_upsert(self) -> None:
        order: list[str] = []
        bot = MagicMock()
        bot.shared_pg = None
        bot.db = MagicMock()

        async def _fake_upsert(*_args: object, **_kwargs: object) -> None:
            order.append("upsert")

        bot.db.upsert_user_profile = AsyncMock(side_effect=_fake_upsert)

        modal = ProfileEditModal(
            bot,
            current_bio="hello",
            current_color="#abcdef",
            current_banner="",
        )
        interaction = _make_interaction()
        interaction.guild = MagicMock(spec=discord.Guild)
        interaction.guild.id = 1
        interaction.user = MagicMock(spec=discord.Member)
        interaction.user.id = 42

        async def _fake_defer(**_kwargs: object) -> None:
            order.append("defer")

        interaction.response.defer = AsyncMock(side_effect=_fake_defer)

        await modal.on_submit(interaction)
        self.assertEqual(order, ["defer", "upsert"])
        interaction.followup.send.assert_awaited_once()

    async def test_embed_builder_modal_defers_before_channel_send(self) -> None:
        order: list[str] = []
        modal = EmbedBuilderModal()
        modal.titulo._value = "Aviso"
        modal.descricao._value = "Conteúdo"
        modal.cor_hex._value = ""
        modal.imagem_url._value = ""
        modal.rodape._value = ""

        interaction = _make_interaction()
        interaction.guild = MagicMock(spec=discord.Guild)
        interaction.guild.name = "Guild"
        channel = MagicMock(spec=discord.TextChannel)

        async def _fake_defer(**_kwargs: object) -> None:
            order.append("defer")

        async def _fake_send(**_kwargs: object) -> None:
            order.append("channel_send")

        interaction.response.defer = AsyncMock(side_effect=_fake_defer)
        channel.send = AsyncMock(side_effect=_fake_send)
        interaction.channel = channel

        await modal.on_submit(interaction)
        self.assertEqual(order, ["defer", "channel_send"])
        interaction.followup.send.assert_awaited_once()
