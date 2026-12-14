from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from kira.cogs.automod import AutoMod, FLOOD_MAX_MESSAGES


class _FakeMember(discord.Member):  # type: ignore[misc]
    def __init__(self, member_id: int, *, top_role: int = 10) -> None:
        self._id = member_id
        self._bot = False
        self._roles: list[object] = []
        self._top_role = top_role
        self._mention = f"<@{member_id}>"
        self._guild_permissions = SimpleNamespace(administrator=False)
        self.timeout = AsyncMock()

    @property
    def id(self) -> int:
        return self._id

    @property
    def bot(self) -> bool:
        return self._bot

    @property
    def roles(self) -> list[object]:
        return self._roles

    @property
    def top_role(self) -> int:
        return self._top_role

    @property
    def mention(self) -> str:
        return self._mention

    @property
    def guild_permissions(self) -> SimpleNamespace:
        return self._guild_permissions


def _make_message(guild: object, member: _FakeMember, content: str = "hello") -> SimpleNamespace:
    channel = SimpleNamespace(
        id=500,
        parent_id=None,
        mention="#geral",
        send=AsyncMock(),
    )
    return SimpleNamespace(
        guild=guild,
        author=member,
        webhook_id=None,
        is_system=lambda: False,
        channel=channel,
        content=content,
        delete=AsyncMock(),
    )


class TestAutoModBoundedBuckets(unittest.IsolatedAsyncioTestCase):
    def _make_bot(self) -> SimpleNamespace:
        config = {
            "canal_armadilha": None,
            "staff_role_ids": "[]",
            "automod_anti_invite": 0,
            "automod_anti_flood": 1,
            "canal_logs": None,
            "canal_punicoes": None,
        }
        db = SimpleNamespace(
            get_guild_config=AsyncMock(return_value=config),
            parse_staff_roles=lambda _raw: [],
        )
        return SimpleNamespace(db=db)

    def _make_guild(self, guild_id: int = 1) -> SimpleNamespace:
        return SimpleNamespace(
            id=guild_id,
            name="TestGuild",
            owner_id=999,
            me=SimpleNamespace(top_role=100, mention="<@bot>"),
            get_channel=lambda _cid: None,
        )

    async def test_prunes_expired_buckets_and_preserves_active_ones(self) -> None:
        now = 100.0
        with patch("kira.cogs.automod._monotonic", side_effect=lambda: now):
            cog = AutoMod(self._make_bot(), max_buckets=10, prune_interval=10.0)  # type: ignore[arg-type]
            guild = self._make_guild()
            u1, u2, u3 = _FakeMember(1), _FakeMember(2), _FakeMember(3)

            await cog.on_message(_make_message(guild, u1))  # type: ignore[arg-type]
            now = 108.0
            await cog.on_message(_make_message(guild, u2))  # type: ignore[arg-type]
            # Advance past prune_interval (10s) so u1 (>5s old) is pruned, u2 (<=5s old) kept
            now = 111.0
            await cog.on_message(_make_message(guild, u3))  # type: ignore[arg-type]

            self.assertNotIn((1, 1), cog._flood_buckets)
            self.assertIn((1, 2), cog._flood_buckets)
            self.assertIn((1, 3), cog._flood_buckets)

    async def test_flood_trigger_pops_bucket_completely(self) -> None:
        now = 200.0
        with patch("kira.cogs.automod._monotonic", side_effect=lambda: now):
            cog = AutoMod(self._make_bot(), max_buckets=10, prune_interval=30.0)  # type: ignore[arg-type]
            guild = self._make_guild()
            u1 = _FakeMember(1)

            msgs = []
            for _ in range(FLOOD_MAX_MESSAGES):
                m = _make_message(guild, u1)
                msgs.append(m)
                await cog.on_message(m)  # type: ignore[arg-type]
                now += 0.2

            u1.timeout.assert_awaited_once()
            for m in msgs:
                m.delete.assert_awaited_once()
            # Key must be removed completely, not left as an empty deque
            self.assertNotIn((1, 1), cog._flood_buckets)

    async def test_hard_cap_evicts_least_recently_active_bucket(self) -> None:
        now = 300.0
        with patch("kira.cogs.automod._monotonic", side_effect=lambda: now):
            cog = AutoMod(self._make_bot(), max_buckets=2, prune_interval=60.0)  # type: ignore[arg-type]
            guild = self._make_guild()
            u1, u2, u3 = _FakeMember(1), _FakeMember(2), _FakeMember(3)

            await cog.on_message(_make_message(guild, u1))  # type: ignore[arg-type]
            now += 0.5
            await cog.on_message(_make_message(guild, u2))  # type: ignore[arg-type]
            now += 0.5
            # Touch u1 again -> updates recency so u2 becomes least recently active
            await cog.on_message(_make_message(guild, u1))  # type: ignore[arg-type]
            now += 0.5
            # u3 arrives within 5s window -> hard cap (2) must evict u2, keeping u1 and u3
            await cog.on_message(_make_message(guild, u3))  # type: ignore[arg-type]

            self.assertEqual(len(cog._flood_buckets), 2)
            self.assertEqual(list(cog._flood_buckets.keys()), [(1, 1), (1, 3)])


if __name__ == "__main__":
    unittest.main()
