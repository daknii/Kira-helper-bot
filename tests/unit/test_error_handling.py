from __future__ import annotations

import ast
import logging
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord import app_commands

from kira.cogs.leveling import Leveling
from kira.cogs.profile import Profile, ProfileEditModal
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


def _is_command_decorator(dec: ast.expr) -> bool:
    return (
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Attribute)
        and dec.func.attr == "command"
    )


def _is_interaction_response(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and "interaction.response." in ast.unparse(node.value.func)
    )


def _find_awaits_before_response(
    stmts: list[ast.stmt], responded: bool = False
) -> tuple[list[tuple[int, str]], bool]:
    issues: list[tuple[int, str]] = []
    for stmt in stmts:
        if responded:
            break
        if isinstance(stmt, ast.Expr) and _is_interaction_response(stmt.value):
            responded = True
            continue
        if isinstance(stmt, ast.Return):
            if stmt.value is not None:
                for sub in ast.walk(stmt.value):
                    if isinstance(sub, ast.Await) and not _is_interaction_response(sub):
                        issues.append((stmt.lineno, ast.unparse(sub)))
            return issues, True
        if isinstance(stmt, ast.If):
            for sub in ast.walk(stmt.test):
                if isinstance(sub, ast.Await) and not _is_interaction_response(sub):
                    issues.append((stmt.lineno, ast.unparse(sub)))
            b_issues, b_term = _find_awaits_before_response(stmt.body, responded)
            e_issues, e_term = _find_awaits_before_response(stmt.orelse, responded)
            issues.extend(b_issues)
            issues.extend(e_issues)
            if b_term and e_term:
                responded = True
            continue
        if isinstance(stmt, ast.Try):
            b_issues, b_term = _find_awaits_before_response(stmt.body, responded)
            issues.extend(b_issues)
            for handler in stmt.handlers:
                h_issues, _ = _find_awaits_before_response(handler.body, responded)
                issues.extend(h_issues)
            if stmt.orelse:
                o_issues, _ = _find_awaits_before_response(
                    stmt.orelse, responded or b_term
                )
                issues.extend(o_issues)
            if b_term:
                responded = True
            continue
        stmt_responded = False
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Await):
                if _is_interaction_response(sub):
                    stmt_responded = True
                else:
                    issues.append((stmt.lineno, ast.unparse(sub)))
        if stmt_responded:
            responded = True
    return issues, responded


class TestSlashCommandDeferral(unittest.IsolatedAsyncioTestCase):
    async def test_editar_perfil_opens_modal_with_empty_defaults_on_db_timeout(
        self,
    ) -> None:
        async def _slow_profile(_guild_id: int, _user_id: int):
            raise TimeoutError()

        bot = SimpleNamespace(
            shared_pg=SimpleNamespace(get_user_profile=AsyncMock(side_effect=_slow_profile)),
            db=SimpleNamespace(),
        )
        cog = Profile(bot)  # type: ignore[arg-type]
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=10, name="GuildA"),
            user=SimpleNamespace(id=20),
            response=SimpleNamespace(send_modal=AsyncMock()),
        )

        await cog.editar_perfil.callback(cog, interaction)  # type: ignore[arg-type]

        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, ProfileEditModal)
        self.assertEqual(modal.bio_input.default, "")
        self.assertEqual(modal.color_input.default, "")
        self.assertEqual(modal.banner_input.default, "")

    async def test_xp_command_defers_before_db_access(self) -> None:
        order: list[str] = []

        async def _get_xp(_guild_id: int, _user_id: int):
            order.append("get_user_xp")
            return {"level": 3, "xp": 120, "messages": 15}

        async def _get_rank(_guild_id: int, _user_id: int):
            order.append("get_user_rank")
            return 2

        bot = SimpleNamespace(
            shared_pg=None,
            db=SimpleNamespace(
                get_user_xp=AsyncMock(side_effect=_get_xp),
                get_user_rank=AsyncMock(side_effect=_get_rank),
            ),
        )
        cog = Leveling(bot)  # type: ignore[arg-type]
        member = discord.Member.__new__(discord.Member)
        target = SimpleNamespace(
            id=55,
            display_name="KiraTester",
            display_avatar=SimpleNamespace(url="https://example.com/avatar.png"),
        )
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=10, name="GuildA"),
            user=member,
            response=SimpleNamespace(
                defer=AsyncMock(side_effect=lambda **_kw: order.append("defer")),
                send_message=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        with patch("kira.cogs.leveling.isinstance", return_value=True):
            await cog.xp.callback(cog, interaction, target)  # type: ignore[arg-type]

        self.assertEqual(order, ["defer", "get_user_xp", "get_user_rank"])
        interaction.followup.send.assert_awaited_once()

    def test_ast_all_slash_commands_defer_before_async_io(self) -> None:
        cogs_dir = Path(__file__).resolve().parents[2] / "kira" / "cogs"
        offenders: list[str] = []
        saw_editar_perfil = False

        for py_file in sorted(cogs_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.AsyncFunctionDef):
                    continue
                if not any(_is_command_decorator(d) for d in node.decorator_list):
                    continue
                issues, _ = _find_awaits_before_response(node.body)
                if (py_file.name, node.name) == ("profile.py", "editar_perfil"):
                    saw_editar_perfil = True
                    # Modal command cannot defer; must bound pre-modal lookup with asyncio.wait_for
                    self.assertTrue(
                        all("asyncio.wait_for" in expr for _, expr in issues),
                        f"editar_perfil has unbounded await before send_modal: {issues}",
                    )
                    continue
                for lineno, expr in issues:
                    offenders.append(
                        f"{py_file.name}:{lineno} {node.name} awaits before response/defer: {expr}"
                    )

        self.assertTrue(saw_editar_perfil)
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
