from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from kira.cogs.setup import Setup
from kira.db.db import Database


class TestBackupDbCommand(unittest.IsolatedAsyncioTestCase):
    async def _invoke_backup_db(self, cog: Setup, interaction: object) -> None:
        await cog.backup_db.callback(cog, interaction)  # type: ignore[arg-type]

    def _make_interaction(self, *, send_side_effect=None) -> SimpleNamespace:
        return SimpleNamespace(
            user=SimpleNamespace(send=AsyncMock(side_effect=send_side_effect)),
            response=SimpleNamespace(
                send_message=AsyncMock(),
                defer=AsyncMock(),
            ),
            followup=SimpleNamespace(
                send=AsyncMock(),
            ),
        )

    async def test_rejects_non_owner(self) -> None:
        bot = SimpleNamespace(
            is_owner=AsyncMock(return_value=False),
            db=SimpleNamespace(create_verified_backup=AsyncMock()),
        )
        cog = Setup(bot)  # type: ignore[arg-type]
        interaction = self._make_interaction()

        await self._invoke_backup_db(cog, interaction)

        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        bot.db.create_verified_backup.assert_not_awaited()

    async def test_sends_valid_sqlite_snapshot_and_cleans_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            db = Database(db_path)
            await db.init_db()
            await db.upsert_guild_config(7, canal_logs=777)

            captured_bytes: list[bytes] = []
            created_tmp_dirs: list[Path] = []
            orig_tempdir = tempfile.TemporaryDirectory

            class _TrackingTempDir(orig_tempdir):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    created_tmp_dirs.append(Path(self.name))

            async def capture_dm(*args, **kwargs):
                file_obj: discord.File = kwargs["file"]
                captured_bytes.append(file_obj.fp.read())

            bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), db=db)
            cog = Setup(bot)  # type: ignore[arg-type]
            interaction = self._make_interaction(send_side_effect=capture_dm)

            try:
                with patch("kira.cogs.setup.tempfile.TemporaryDirectory", _TrackingTempDir):
                    await self._invoke_backup_db(cog, interaction)
            finally:
                await db.close()

            self.assertEqual(len(captured_bytes), 1)
            self.assertEqual(len(created_tmp_dirs), 1)
            # Temp directory and snapshot must be removed after DM send
            self.assertFalse(created_tmp_dirs[0].exists())

            # Uploaded bytes must be a valid, intact SQLite database
            restored_path = Path(tmp) / "restored.db"
            restored_path.write_bytes(captured_bytes[0])
            conn = sqlite3.connect(restored_path)
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(
                    conn.execute("SELECT canal_logs FROM guild_config WHERE guild_id = 7").fetchone()[0],
                    777,
                )
            finally:
                conn.close()

            interaction.followup.send.assert_awaited_once()

    async def test_cleans_temp_dir_on_forbidden_and_http_exception(self) -> None:
        for exc in (
            discord.Forbidden.__new__(discord.Forbidden),
            discord.HTTPException.__new__(discord.HTTPException),
        ):
            with self.subTest(exc=type(exc).__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    db_path = Path(tmp) / "bot.db"
                    db = Database(db_path)
                    await db.init_db()

                    created_tmp_dirs: list[Path] = []
                    orig_tempdir = tempfile.TemporaryDirectory

                    class _TrackingTempDir(orig_tempdir):
                        def __init__(self, *args, **kwargs):
                            super().__init__(*args, **kwargs)
                            created_tmp_dirs.append(Path(self.name))

                    bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), db=db)
                    cog = Setup(bot)  # type: ignore[arg-type]
                    interaction = self._make_interaction(send_side_effect=exc)

                    try:
                        with patch("kira.cogs.setup.tempfile.TemporaryDirectory", _TrackingTempDir):
                            await self._invoke_backup_db(cog, interaction)
                    finally:
                        await db.close()

                    self.assertEqual(len(created_tmp_dirs), 1)
                    self.assertFalse(created_tmp_dirs[0].exists())
                    interaction.followup.send.assert_awaited_once()

    async def test_backup_error_handled_without_leaking_paths_and_cleans_temp_dir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            db = Database(db_path)
            await db.init_db()

            created_tmp_dirs: list[Path] = []
            orig_tempdir = tempfile.TemporaryDirectory

            class _TrackingTempDir(orig_tempdir):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    created_tmp_dirs.append(Path(self.name))

            bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), db=db)
            cog = Setup(bot)  # type: ignore[arg-type]
            interaction = self._make_interaction()

            try:
                with (
                    patch("kira.cogs.setup.tempfile.TemporaryDirectory", _TrackingTempDir),
                    patch.object(
                        db,
                        "create_verified_backup",
                        side_effect=OSError(f"No space left on device: {tmp}"),
                    ),
                    self.assertLogs("kira_bot.setup", level="ERROR"),
                ):
                    await self._invoke_backup_db(cog, interaction)
            finally:
                await db.close()

            self.assertEqual(len(created_tmp_dirs), 1)
            self.assertFalse(created_tmp_dirs[0].exists())
            interaction.user.send.assert_not_awaited()
            interaction.followup.send.assert_awaited_once()
            embed = interaction.followup.send.await_args.kwargs["embed"]
            self.assertNotIn(tmp, embed.description)
            self.assertNotIn("No space", embed.description)


class TestSyncCommand(unittest.IsolatedAsyncioTestCase):
    async def _invoke_sync(self, cog: Setup, interaction: object, escopo=None) -> None:
        await cog.sync_commands.callback(cog, interaction, escopo)  # type: ignore[arg-type]

    def _make_interaction(self, *, guild=None) -> SimpleNamespace:
        return SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=1),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    async def test_rejects_non_owner(self) -> None:
        tree = SimpleNamespace(sync=AsyncMock(), copy_global_to=AsyncMock())
        bot = SimpleNamespace(is_owner=AsyncMock(return_value=False), tree=tree)
        cog = Setup(bot)  # type: ignore[arg-type]
        interaction = self._make_interaction(guild=SimpleNamespace(id=10, name="GuildA"))

        await self._invoke_sync(cog, interaction)

        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        tree.sync.assert_not_awaited()

    async def test_servidor_scope_syncs_only_current_guild_not_global(self) -> None:
        guild = SimpleNamespace(id=10, name="GuildA")
        copied: list[object] = []
        tree = SimpleNamespace(
            copy_global_to=lambda *, guild: copied.append(guild),
            sync=AsyncMock(return_value=[object(), object(), object()]),
        )
        bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), tree=tree)
        cog = Setup(bot)  # type: ignore[arg-type]
        interaction = self._make_interaction(guild=guild)

        choice = discord.app_commands.Choice(name="servidor", value="servidor")
        await self._invoke_sync(cog, interaction, choice)

        self.assertEqual(copied, [guild])
        tree.sync.assert_awaited_once_with(guild=guild)
        interaction.followup.send.assert_awaited_once()
        embed = interaction.followup.send.await_args.kwargs["embed"]
        self.assertIn("3", embed.description)
        self.assertIn("guilda", embed.description)

    async def test_servidor_scope_in_dm_is_rejected(self) -> None:
        tree = SimpleNamespace(sync=AsyncMock(), copy_global_to=AsyncMock())
        bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), tree=tree)
        cog = Setup(bot)  # type: ignore[arg-type]
        interaction = self._make_interaction(guild=None)

        choice = discord.app_commands.Choice(name="servidor", value="servidor")
        await self._invoke_sync(cog, interaction, choice)

        interaction.response.send_message.assert_awaited_once()
        tree.sync.assert_not_awaited()

    async def test_global_scope_syncs_globally(self) -> None:
        tree = SimpleNamespace(
            copy_global_to=AsyncMock(),
            sync=AsyncMock(return_value=[object()]),
        )
        bot = SimpleNamespace(is_owner=AsyncMock(return_value=True), tree=tree)
        cog = Setup(bot)  # type: ignore[arg-type]
        interaction = self._make_interaction(guild=SimpleNamespace(id=10, name="GuildA"))

        choice = discord.app_commands.Choice(name="global", value="global")
        await self._invoke_sync(cog, interaction, choice)

        tree.copy_global_to.assert_not_called()
        tree.sync.assert_awaited_once_with()
        interaction.followup.send.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
