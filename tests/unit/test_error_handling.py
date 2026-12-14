from __future__ import annotations

import logging
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord import app_commands

from main import (
    KiraBot,
    handle_app_command_error,
    parse_sync_config,
    resolve_log_level,
    sync_command_tree,
)


async def _noop_callback(interaction: discord.Interaction) -> None:
    return None


def _make_interaction(*, is_done: bool = False, command_name: str = "teste") -> SimpleNamespace:
    return SimpleNamespace(
        command=SimpleNamespace(qualified_name=command_name),
        guild_id=111,
        channel_id=222,
        user=SimpleNamespace(id=333),
        response=SimpleNamespace(
            is_done=lambda: is_done,
            send_message=AsyncMock(),
        ),
        followup=SimpleNamespace(
            send=AsyncMock(),
        ),
    )


class TestGlobalAppCommandErrorHandler(unittest.IsolatedAsyncioTestCase):
    async def test_unanswered_interaction_uses_response_send_message(self) -> None:
        interaction = _make_interaction(is_done=False)
        err = app_commands.MissingPermissions(["administrator"])

        with self.assertLogs("kira_bot", level="WARNING") as cm:
            await handle_app_command_error(interaction, err)  # type: ignore[arg-type]

        interaction.response.send_message.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIn("permissão", kwargs["embed"].description)
        self.assertTrue(any("WARNING" in line for line in cm.output))

    async def test_deferred_interaction_uses_followup_send(self) -> None:
        interaction = _make_interaction(is_done=True)
        err = app_commands.BotMissingPermissions(["manage_roles"])

        with self.assertLogs("kira_bot", level="WARNING"):
            await handle_app_command_error(interaction, err)  # type: ignore[arg-type]

        interaction.followup.send.assert_awaited_once()
        interaction.response.send_message.assert_not_awaited()
        kwargs = interaction.followup.send.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIn("permissões necessárias", kwargs["embed"].description)

    async def test_expected_user_facing_errors_produce_appropriate_messages(self) -> None:
        dummy_cmd = app_commands.Command(
            name="dummy",
            description="dummy",
            callback=_noop_callback,
        )
        cases: list[tuple[app_commands.AppCommandError, str]] = [
            (app_commands.MissingRole("Staff"), "cargo necessário"),
            (app_commands.NoPrivateMessage(), "dentro de um servidor"),
            (
                app_commands.CommandOnCooldown(app_commands.Cooldown(1, 10.0), 4.25),
                "4.2s",
            ),
            (app_commands.CheckFailure("denied"), "não tem permissão"),
            (
                app_commands.TransformerError(
                    "bad",
                    discord.AppCommandOptionType.integer,
                    SimpleNamespace(_error_display_name="int"),  # type: ignore[arg-type]
                ),
                "parâmetros informados é inválido",
            ),
            (
                app_commands.CommandNotFound("oldcmd", [], discord.AppCommandType.chat_input),
                "não está disponível",
            ),
            (
                app_commands.CommandInvokeError(
                    dummy_cmd, discord.Forbidden.__new__(discord.Forbidden)
                ),
                "permissão suficiente",
            ),
        ]

        for err, expected_substr in cases:
            with self.subTest(err=type(err).__name__):
                interaction = _make_interaction(is_done=False)
                with self.assertLogs("kira_bot", level="WARNING"):
                    await handle_app_command_error(interaction, err)  # type: ignore[arg-type]
                embed = interaction.response.send_message.await_args.kwargs["embed"]
                self.assertIn(expected_substr, embed.description)

    async def test_unexpected_internal_error_logs_traceback_and_hides_details_from_user(
        self,
    ) -> None:
        dummy_cmd = app_commands.Command(
            name="perfil",
            description="perfil",
            callback=_noop_callback,
        )
        secret_exc = RuntimeError("sqlite failure at /secret/path/bot.db token=XYZ123")
        err = app_commands.CommandInvokeError(dummy_cmd, secret_exc)
        interaction = _make_interaction(is_done=True, command_name="perfil")

        with self.assertLogs("kira_bot", level="ERROR") as cm:
            await handle_app_command_error(interaction, err)  # type: ignore[arg-type]

        # Server logs contain the error details
        self.assertTrue(any("ERROR" in line and "perfil" in line for line in cm.output))

        # Discord user receives only a generic safe message
        interaction.followup.send.assert_awaited_once()
        kwargs = interaction.followup.send.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        desc = kwargs["embed"].description
        self.assertIn("erro interno", desc)
        self.assertNotIn("secret", desc)
        self.assertNotIn("bot.db", desc)
        self.assertNotIn("XYZ123", desc)
        self.assertNotIn("RuntimeError", desc)

    async def test_fail_safe_when_logging_raises(self) -> None:
        interaction = _make_interaction(is_done=False)
        err = app_commands.CheckFailure("denied")

        with patch("main.logger.log", side_effect=OSError("broken log stream")):
            await handle_app_command_error(interaction, err)  # type: ignore[arg-type]

        # User still receives the ephemeral response and no exception escapes
        interaction.response.send_message.assert_awaited_once()

    async def test_fail_safe_when_response_delivery_fails(self) -> None:
        for is_done, exc in (
            (False, discord.NotFound.__new__(discord.NotFound)),
            (True, discord.HTTPException.__new__(discord.HTTPException)),
            (False, RuntimeError("transport closed")),
        ):
            with self.subTest(is_done=is_done, exc=type(exc).__name__):
                interaction = _make_interaction(is_done=is_done)
                if is_done:
                    interaction.followup.send.side_effect = exc
                else:
                    interaction.response.send_message.side_effect = exc

                with self.assertLogs("kira_bot", level="WARNING"):
                    await handle_app_command_error(
                        interaction, app_commands.CheckFailure("denied")  # type: ignore[arg-type]
                    )

    def test_kira_bot_registers_global_tree_error_handler(self) -> None:
        bot = KiraBot()
        self.assertIs(bot.tree.on_error, handle_app_command_error)


class TestCommandTreeSyncConfig(unittest.IsolatedAsyncioTestCase):
    def test_parse_sync_config_modes(self) -> None:
        self.assertEqual(parse_sync_config({}), (True, None, False, False))
        self.assertEqual(
            parse_sync_config({"SYNC_COMMANDS_ON_STARTUP": ""}),
            (True, None, False, False),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_COMMANDS_ON_STARTUP": "YES"}),
            (True, None, False, False),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_COMMANDS_ON_STARTUP": "false"}),
            (False, None, False, False),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_COMMANDS_ON_STARTUP": "flase"}),
            (False, None, True, False),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_GUILD_ID": "123456789"}),
            (True, 123456789, False, False),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_GUILD_ID": "not-a-number"}),
            (True, None, False, True),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_GUILD_ID": "123_456"}),
            (True, None, False, True),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_GUILD_ID": "0"}),
            (True, None, False, True),
        )
        self.assertEqual(
            parse_sync_config({"SYNC_GUILD_ID": "-42"}),
            (True, None, False, True),
        )
        self.assertEqual(
            parse_sync_config({"PRIMARY_GUILD_ID": "987654321"}),
            (True, 987654321, False, False),
        )
        self.assertEqual(
            parse_sync_config(
                {"SYNC_GUILD_ID": "111", "PRIMARY_GUILD_ID": "222"}
            ),
            (True, 111, False, False),
        )

    def test_resolve_log_level_and_db_path(self) -> None:
        self.assertEqual(resolve_log_level(None), logging.INFO)
        self.assertEqual(resolve_log_level(""), logging.INFO)
        self.assertEqual(resolve_log_level("debug"), logging.DEBUG)
        self.assertEqual(resolve_log_level("WARNING"), logging.WARNING)
        self.assertEqual(resolve_log_level("ERROR"), logging.ERROR)
        self.assertEqual(resolve_log_level("invalid"), logging.INFO)

        with patch.dict(
            "os.environ",
            {"DB_PATH": "/app/data/bot.db", "DATABASE_URL": "", "SHARED_DATABASE_URL": ""},
            clear=False,
        ):
            bot = KiraBot()
            self.assertEqual(bot.db_path, Path("/app/data/bot.db"))
            self.assertEqual(bot.db.db_path, Path("/app/data/bot.db"))

    async def test_invalid_sync_enabled_value_logs_warning_and_skips_sync(self) -> None:
        tree = SimpleNamespace(
            sync=AsyncMock(return_value=[]),
            copy_global_to=AsyncMock(),
        )
        with self.assertLogs("kira_bot", level="WARNING") as cm:
            result = await sync_command_tree(
                tree, {"SYNC_COMMANDS_ON_STARTUP": "flase"}  # type: ignore[arg-type]
            )
        self.assertEqual(result, [])
        tree.sync.assert_not_awaited()
        self.assertTrue(
            any("SYNC_COMMANDS_ON_STARTUP inválido" in line for line in cm.output)
        )

    async def test_sync_disabled_performs_zero_sync_calls(self) -> None:
        """Confirms SYNC_COMMANDS_ON_STARTUP=false does not register any commands (including /sync)."""
        tree = SimpleNamespace(
            sync=AsyncMock(return_value=[]),
            copy_global_to=AsyncMock(),
        )
        with self.assertLogs("kira_bot", level="INFO"):
            result = await sync_command_tree(
                tree, {"SYNC_COMMANDS_ON_STARTUP": "false"}  # type: ignore[arg-type]
            )
        self.assertEqual(result, [])
        tree.sync.assert_not_awaited()

    async def test_invalid_guild_id_skips_sync_without_global_fallback(self) -> None:
        tree = SimpleNamespace(
            sync=AsyncMock(return_value=[]),
            copy_global_to=AsyncMock(),
        )
        with self.assertLogs("kira_bot", level="WARNING") as cm:
            result = await sync_command_tree(
                tree, {"SYNC_GUILD_ID": "invalid_id"}  # type: ignore[arg-type]
            )
        self.assertEqual(result, [])
        tree.sync.assert_not_awaited()
        self.assertTrue(any("SYNC_GUILD_ID inválido" in line for line in cm.output))

    async def test_valid_guild_id_syncs_only_that_guild(self) -> None:
        copied_guilds: list[object] = []
        tree = SimpleNamespace(
            copy_global_to=lambda *, guild: copied_guilds.append(guild),
            sync=AsyncMock(return_value=[object(), object()]),
        )
        with self.assertLogs("kira_bot", level="INFO"):
            result = await sync_command_tree(
                tree, {"SYNC_GUILD_ID": "987654321"}  # type: ignore[arg-type]
            )
        self.assertEqual(len(result), 2)
        self.assertEqual(len(copied_guilds), 1)
        self.assertEqual(getattr(copied_guilds[0], "id", None), 987654321)
        tree.sync.assert_awaited_once()
        sync_kwargs = tree.sync.await_args.kwargs
        self.assertEqual(sync_kwargs["guild"].id, 987654321)

    async def test_default_env_syncs_globally(self) -> None:
        tree = SimpleNamespace(
            sync=AsyncMock(return_value=[object()]),
            copy_global_to=AsyncMock(),
        )
        with self.assertLogs("kira_bot", level="INFO"):
            result = await sync_command_tree(tree, {})  # type: ignore[arg-type]
        self.assertEqual(len(result), 1)
        tree.sync.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
