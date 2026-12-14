from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from kira.core.discord_helpers import (
    DEFAULT_COLOR,
    is_staff_member,
    normalize_hex_color,
    parse_hex_color,
    send_log,
    send_punishment,
)


class _FakeMember(discord.Member):  # type: ignore[misc]
    def __init__(
        self,
        member_id: int,
        *,
        admin: bool = False,
        manage_guild: bool = False,
        manage_roles: bool = False,
        moderate_members: bool = False,
        role_ids: list[int] | None = None,
    ) -> None:
        self._id = member_id
        self._guild_permissions = SimpleNamespace(
            administrator=admin,
            manage_guild=manage_guild,
            manage_roles=manage_roles,
            moderate_members=moderate_members,
        )
        self._roles = [SimpleNamespace(id=rid) for rid in (role_ids or [])]

    @property
    def id(self) -> int:
        return self._id

    @property
    def guild_permissions(self) -> SimpleNamespace:
        return self._guild_permissions

    @property
    def roles(self) -> list[object]:
        return self._roles


class _FakeTextChannel(discord.TextChannel):  # type: ignore[misc]
    def __init__(self, *, send_side_effect=None) -> None:
        self.send = AsyncMock(side_effect=send_side_effect)


class TestHexColorHelpers(unittest.TestCase):
    def test_normalize_hex_color(self) -> None:
        self.assertEqual(normalize_hex_color(None), "")
        self.assertEqual(normalize_hex_color("   "), "")
        self.assertEqual(normalize_hex_color("#d4af37"), "#D4AF37")
        self.assertEqual(normalize_hex_color("2b2d31"), "#2B2D31")
        self.assertIsNone(normalize_hex_color("#12345"))
        self.assertIsNone(normalize_hex_color("#ZZZZZZ"))

    def test_parse_hex_color(self) -> None:
        self.assertEqual(parse_hex_color(None), DEFAULT_COLOR)
        self.assertEqual(parse_hex_color(""), DEFAULT_COLOR)
        self.assertEqual(parse_hex_color("#d4af37"), 0xD4AF37)
        self.assertEqual(parse_hex_color("00ff00"), 0x00FF00)
        self.assertIsNone(parse_hex_color("invalid"))


class TestStaffAuthorization(unittest.IsolatedAsyncioTestCase):
    def _make_db(self, staff_roles: list[int]) -> SimpleNamespace:
        return SimpleNamespace(
            get_staff_roles=AsyncMock(return_value=staff_roles),
            parse_staff_roles=lambda raw: staff_roles,
        )

    def _make_guild(self, owner_id: int = 999) -> SimpleNamespace:
        return SimpleNamespace(id=1, owner_id=owner_id, name="TestGuild")

    async def test_option_a_allows_admin_and_staff_roles_but_rejects_manage_guild_and_roles(
        self,
    ) -> None:
        db = self._make_db([100])
        guild = self._make_guild()

        admin = _FakeMember(1, admin=True)
        staff = _FakeMember(2, role_ids=[100])
        manage_guild_only = _FakeMember(3, manage_guild=True)
        manage_roles_only = _FakeMember(4, manage_roles=True)
        regular = _FakeMember(5)

        self.assertTrue(await is_staff_member(db, guild, admin))  # type: ignore[arg-type]
        self.assertTrue(await is_staff_member(db, guild, staff))  # type: ignore[arg-type]
        self.assertFalse(await is_staff_member(db, guild, manage_guild_only))  # type: ignore[arg-type]
        self.assertFalse(await is_staff_member(db, guild, manage_roles_only))  # type: ignore[arg-type]
        self.assertFalse(await is_staff_member(db, guild, regular))  # type: ignore[arg-type]

    async def test_native_perm_and_allow_owner_flags(self) -> None:
        db = self._make_db([])
        guild = self._make_guild(owner_id=77)

        mod = _FakeMember(10, moderate_members=True)
        owner = _FakeMember(77)

        self.assertTrue(
            await is_staff_member(db, guild, mod, native_perm="moderate_members")  # type: ignore[arg-type]
        )
        self.assertFalse(
            await is_staff_member(db, guild, mod, native_perm="ban_members")  # type: ignore[arg-type]
        )
        self.assertFalse(await is_staff_member(db, guild, owner, allow_owner=False))  # type: ignore[arg-type]
        self.assertTrue(await is_staff_member(db, guild, owner, allow_owner=True))  # type: ignore[arg-type]
        self.assertFalse(await is_staff_member(db, None, mod))  # type: ignore[arg-type]
        self.assertFalse(await is_staff_member(db, guild, object()))  # type: ignore[arg-type]


class TestLogAndPunishmentDispatch(unittest.IsolatedAsyncioTestCase):
    async def test_send_log_sets_timestamp_and_footer_and_handles_errors(self) -> None:
        channel = _FakeTextChannel()
        guild = SimpleNamespace(
            id=1,
            name="KiraServer",
            get_channel=lambda cid: channel if cid == 50 else None,
        )
        db = SimpleNamespace(
            get_guild_config=AsyncMock(return_value={"canal_logs": 50}),
        )

        embed = discord.Embed(title="log · teste", description="ok", color=DEFAULT_COLOR)
        sent = await send_log(db, guild, embed)  # type: ignore[arg-type]
        self.assertTrue(sent)
        self.assertIsNotNone(embed.timestamp)
        self.assertEqual(embed.footer.text, "kiraserver")
        channel.send.assert_awaited_once_with(embed=embed)

        # Forbidden returns False without raising
        forbidden_ch = _FakeTextChannel(
            send_side_effect=discord.Forbidden.__new__(discord.Forbidden)
        )
        guild_forbidden = SimpleNamespace(
            id=1,
            name="KiraServer",
            get_channel=lambda _cid: forbidden_ch,
        )
        self.assertFalse(await send_log(db, guild_forbidden, embed))  # type: ignore[arg-type]

    async def test_send_punishment_formats_duration_and_sends(self) -> None:
        channel = _FakeTextChannel()
        guild = SimpleNamespace(
            id=1,
            name="KiraServer",
            get_channel=lambda cid: channel if cid == 60 else None,
        )
        db = SimpleNamespace(
            get_guild_config=AsyncMock(return_value={"canal_punicoes": 60}),
        )

        sent = await send_punishment(
            db,  # type: ignore[arg-type]
            guild,  # type: ignore[arg-type]
            target_text="<@123> (`123`)",
            action="timeout",
            reason="flood",
            moderator_text="<@999>",
            duration="5 minuto(s)",
        )
        self.assertTrue(sent)
        channel.send.assert_awaited_once()
        embed = channel.send.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "registro de punição")
        self.assertIn("duração · `5 minuto(s)`", embed.description)
        self.assertIn("moderador · <@999>", embed.description)


if __name__ == "__main__":
    unittest.main()
