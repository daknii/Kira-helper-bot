from __future__ import annotations

import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def _ensure_discord_stub() -> None:
    """Stub minimal discord.py symbols if discord is not installed in the test environment."""
    try:
        import discord  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    def _identity_decorator(*args: object, **kwargs: object):
        def _wrap(fn):
            return fn
        return _wrap

    discord_mod = types.ModuleType("discord")
    app_commands_mod = types.ModuleType("discord.app_commands")
    app_commands_mod.command = _identity_decorator  # type: ignore[attr-defined]
    app_commands_mod.describe = _identity_decorator  # type: ignore[attr-defined]
    app_commands_mod.guild_only = _identity_decorator  # type: ignore[attr-defined]
    app_commands_mod.default_permissions = _identity_decorator  # type: ignore[attr-defined]

    ext_mod = types.ModuleType("discord.ext")
    commands_mod = types.ModuleType("discord.ext.commands")

    class _Cog:
        @staticmethod
        def listener(*args: object, **kwargs: object):
            return _identity_decorator()

    commands_mod.Cog = _Cog  # type: ignore[attr-defined]
    ext_mod.commands = commands_mod  # type: ignore[attr-defined]
    discord_mod.app_commands = app_commands_mod  # type: ignore[attr-defined]
    discord_mod.ext = ext_mod  # type: ignore[attr-defined]

    sys.modules["discord"] = discord_mod
    sys.modules["discord.app_commands"] = app_commands_mod
    sys.modules["discord.ext"] = ext_mod
    sys.modules["discord.ext.commands"] = commands_mod


_ensure_discord_stub()

from kira.cogs.leveling import (  # noqa: E402
    Leveling,
    XP_COOLDOWN_SECONDS,
    apply_xp_gain,
    apply_xp_loss,
    xp_for_next_level,
)

import discord  # noqa: E402


class TestLevelingXpMath(unittest.TestCase):
    def test_remove_within_same_level(self) -> None:
        new_xp, new_level, lost_levels, removed = apply_xp_loss(80, 2, 30)
        self.assertEqual((new_xp, new_level, lost_levels, removed), (50, 2, 0, 30))

    def test_remove_single_level_down(self) -> None:
        # Level 1 requires 5*1 + 50*1 + 100 = 155 XP
        new_xp, new_level, lost_levels, removed = apply_xp_loss(30, 2, 100)
        self.assertEqual((new_xp, new_level, lost_levels, removed), (85, 1, 1, 100))

    def test_exact_inverse_of_apply_xp_gain(self) -> None:
        for start_level, start_xp, delta in [
            (0, 0, 1),
            (0, 45, 500),
            (1, 120, 1500),
            (5, 0, 10000),
        ]:
            gained_xp, gained_level, _ = apply_xp_gain(start_xp, start_level, delta)
            restored_xp, restored_level, _, removed = apply_xp_loss(
                gained_xp, gained_level, delta
            )
            self.assertEqual(
                (restored_xp, restored_level, removed),
                (start_xp, start_level, delta),
            )

    def test_boundary_zero_xp_at_positive_level(self) -> None:
        # Level 0 requires 100 XP; losing 1 XP from Level 1 / 0 XP -> Level 0 / 99 XP
        new_xp, new_level, lost_levels, removed = apply_xp_loss(0, 1, 1)
        self.assertEqual((new_xp, new_level, lost_levels, removed), (99, 0, 1, 1))

    def test_clamps_at_level_zero_and_zero_xp(self) -> None:
        # Total cumulative XP at Level 1 + 20 XP = xp_for_next_level(0) + 20 = 120
        expected_total = xp_for_next_level(0) + 20
        new_xp, new_level, lost_levels, removed = apply_xp_loss(20, 1, 500)
        self.assertEqual(
            (new_xp, new_level, lost_levels, removed),
            (0, 0, 1, expected_total),
        )

    def test_zero_loss_is_noop(self) -> None:
        new_xp, new_level, lost_levels, removed = apply_xp_loss(42, 3, 0)
        self.assertEqual((new_xp, new_level, lost_levels, removed), (42, 3, 0, 0))

    def test_already_zero_returns_zero(self) -> None:
        new_xp, new_level, lost_levels, removed = apply_xp_loss(0, 0, 50)
        self.assertEqual((new_xp, new_level, lost_levels, removed), (0, 0, 0, 0))


class _FakeLevelingMember(discord.Member):  # type: ignore[misc]
    def __init__(self, member_id: int) -> None:
        self._id = member_id
        self._bot = False

    @property
    def id(self) -> int:
        return self._id

    @property
    def bot(self) -> bool:
        return self._bot


class TestLevelingBoundedCooldowns(unittest.IsolatedAsyncioTestCase):
    def _make_bot(self) -> SimpleNamespace:
        db = SimpleNamespace(
            get_guild_config=AsyncMock(return_value={"canal_armadilha": None, "canal_levelup": None}),
            get_user_xp=AsyncMock(return_value=None),
            upsert_user_xp=AsyncMock(),
        )
        return SimpleNamespace(db=db)

    def _make_message(self, user_id: int, guild_id: int = 1) -> SimpleNamespace:
        return SimpleNamespace(
            guild=SimpleNamespace(id=guild_id, name="TestGuild"),
            author=_FakeLevelingMember(user_id),
            webhook_id=None,
            is_system=lambda: False,
            channel=SimpleNamespace(id=10, parent_id=None),
        )

    async def test_prunes_expired_cooldowns_while_enforcing_active_ones(self) -> None:
        now = 1000.0
        with patch("kira.cogs.leveling._monotonic", side_effect=lambda: now):
            bot = self._make_bot()
            cog = Leveling(bot, max_cooldowns=10, prune_interval=60.0)  # type: ignore[arg-type]

            await cog.on_message(self._make_message(1))  # type: ignore[arg-type]
            # User 1 within cooldown -> ignored
            now = 1030.0
            await cog.on_message(self._make_message(1))  # type: ignore[arg-type]
            self.assertEqual(bot.db.upsert_user_xp.await_count, 1)

            # User 2 speaks at t=1040 (still active at t=1070)
            now = 1040.0
            await cog.on_message(self._make_message(2))  # type: ignore[arg-type]

            # At t=1070, user 1's cooldown (70s >= 60s) is expired and pruned; user 2 (30s < 60s) stays
            now = 1070.0
            await cog.on_message(self._make_message(3))  # type: ignore[arg-type]

            self.assertNotIn((1, 1), cog._cooldowns)
            self.assertIn((1, 2), cog._cooldowns)
            self.assertIn((1, 3), cog._cooldowns)

            # User 2 is still blocked by active cooldown
            await cog.on_message(self._make_message(2))  # type: ignore[arg-type]
            self.assertEqual(bot.db.upsert_user_xp.await_count, 3)

    async def test_hard_cap_enforced_after_insertion(self) -> None:
        now = 2000.0
        with patch("kira.cogs.leveling._monotonic", side_effect=lambda: now):
            bot = self._make_bot()
            cog = Leveling(bot, max_cooldowns=2, prune_interval=120.0)  # type: ignore[arg-type]

            await cog.on_message(self._make_message(1))  # type: ignore[arg-type]
            now += 1.0
            await cog.on_message(self._make_message(2))  # type: ignore[arg-type]
            now += 1.0
            # All entries are still active (< XP_COOLDOWN_SECONDS), hard cap must evict oldest (user 1)
            self.assertLess(now - 2000.0, XP_COOLDOWN_SECONDS)
            await cog.on_message(self._make_message(3))  # type: ignore[arg-type]

            self.assertEqual(len(cog._cooldowns), 2)
            self.assertEqual(list(cog._cooldowns.keys()), [(1, 2), (1, 3)])


if __name__ == "__main__":
    unittest.main()
