from __future__ import annotations

import sys
import types
import unittest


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

from cogs.leveling import apply_xp_gain, apply_xp_loss, xp_for_next_level  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
