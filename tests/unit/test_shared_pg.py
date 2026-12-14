from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from kira.cogs.leveling import Leveling
from kira.db.db import Database
from kira.db.shared_pg import SharedPostgres


class TestSharedPostgresBridge(unittest.IsolatedAsyncioTestCase):
    async def test_leveling_on_message_skipped_when_shared_pg_enabled(self) -> None:
        bot = MagicMock()
        bot.shared_pg = MagicMock(spec=SharedPostgres)
        bot.db = MagicMock()
        bot.db.get_guild_config = AsyncMock()

        cog = Leveling(bot)
        msg = MagicMock(spec=discord.Message)
        msg.guild = MagicMock(spec=discord.Guild)
        msg.author = MagicMock(spec=discord.Member)
        msg.author.bot = False
        msg.webhook_id = None
        msg.is_system.return_value = False

        await cog.on_message(msg)
        bot.db.get_guild_config.assert_not_awaited()

    async def test_shared_pg_upsert_xp_enqueues_level_up_outbox(self) -> None:
        pg = SharedPostgres("postgresql://fake/db")
        conn = MagicMock()
        conn.execute = AsyncMock()
        conn.fetchrow = AsyncMock(
            return_value={
                "user_id": 10,
                "xp": 5,
                "level": 2,
                "messages": 0,
                "updated_at": "2026-12-13T00:00:00Z",
            }
        )

        tx_ctx = MagicMock()
        tx_ctx.__aenter__ = AsyncMock(return_value=None)
        tx_ctx.__aexit__ = AsyncMock(return_value=None)
        conn.transaction.return_value = tx_ctx

        acq_ctx = MagicMock()
        acq_ctx.__aenter__ = AsyncMock(return_value=conn)
        acq_ctx.__aexit__ = AsyncMock(return_value=None)

        pool = MagicMock()
        pool.acquire.return_value = acq_ctx
        pg._pool = pool

        row = await pg.upsert_user_xp(
            1, 10, xp=5, level=2, xp_delta=250, reached_levels=[1, 2]
        )
        self.assertEqual(row["level"], 2)
        outbox_calls = [
            call
            for call in conn.execute.await_args_list
            if "domain_events_outbox" in str(call.args[0])
        ]
        self.assertEqual(len(outbox_calls), 2)

    async def test_sync_from_local_sqlite_migrates_all_tables(self) -> None:
        local_db = Database(":memory:")
        await local_db.init_db()
        try:
            await local_db.upsert_user_profile(
                1, 42, bio="minha bio", accent_color="#FF0000", banner_url="https://example.com/b.png"
            )
            await local_db.upsert_user_xp(1, 42, xp=50, level=3, messages_delta=12)
            await local_db.add_user_badge(1, 42, "veterano", 99)
            await local_db.upsert_guild_config(1, canal_logs=100, staff_role_ids=[200, 300])
            await local_db.add_warn(1, 42, 99, "spam")

            pg = SharedPostgres("postgresql://fake/db")
            conn = MagicMock()
            conn.execute = AsyncMock()
            tx_ctx = MagicMock()
            tx_ctx.__aenter__ = AsyncMock(return_value=None)
            tx_ctx.__aexit__ = AsyncMock(return_value=None)
            conn.transaction.return_value = tx_ctx
            acq_ctx = MagicMock()
            acq_ctx.__aenter__ = AsyncMock(return_value=conn)
            acq_ctx.__aexit__ = AsyncMock(return_value=None)
            pool = MagicMock()
            pool.acquire.return_value = acq_ctx
            pg._pool = pool

            p_cnt, x_cnt, b_cnt, gc_cnt, w_cnt = await pg.sync_from_local_sqlite(local_db)
            self.assertEqual((p_cnt, x_cnt, b_cnt, gc_cnt, w_cnt), (1, 1, 1, 1, 1))

            executed_sql = [str(call.args[0]) for call in conn.execute.await_args_list]
            self.assertTrue(any("INSERT INTO guild_config" in sql for sql in executed_sql))
            self.assertTrue(any("INSERT INTO warns" in sql for sql in executed_sql))
            self.assertTrue(any("pg_get_serial_sequence('warns', 'id')" in sql for sql in executed_sql))
        finally:
            await local_db.close()

    async def test_ensure_kira_schema_creates_guild_config_and_warns(self) -> None:
        pg = SharedPostgres("postgresql://fake/db")
        conn = MagicMock()
        conn.execute = AsyncMock()
        acq_ctx = MagicMock()
        acq_ctx.__aenter__ = AsyncMock(return_value=conn)
        acq_ctx.__aexit__ = AsyncMock(return_value=None)
        pool = MagicMock()
        pool.acquire.return_value = acq_ctx
        pg._pool = pool

        await pg.ensure_kira_schema()
        executed_sql = [str(call.args[0]) for call in conn.execute.await_args_list]
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS guild_config" in sql for sql in executed_sql))
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS warns" in sql for sql in executed_sql))
        self.assertTrue(any("idx_warns_guild_user" in sql for sql in executed_sql))

    async def test_guild_config_cache_and_invalidation(self) -> None:
        pg = SharedPostgres("postgresql://fake/db")
        pool = MagicMock()
        pool.fetchrow = AsyncMock(
            return_value={"guild_id": 1, "canal_logs": 123, "staff_role_ids": "[10]", "rank_role_ids": "{}"}
        )
        pool.execute = AsyncMock()
        pg._pool = pool

        first = await pg.get_guild_config(1)
        second = await pg.get_guild_config(1)
        self.assertEqual(first, second)
        self.assertEqual(pool.fetchrow.await_count, 1)

        await pg.upsert_guild_config(1, canal_logs=456)
        self.assertEqual(pool.fetchrow.await_count, 2)

    async def test_warns_crud_in_postgres(self) -> None:
        pg = SharedPostgres("postgresql://fake/db")
        conn = MagicMock()
        conn.fetchrow = AsyncMock(side_effect=[{"id": 7}, {"cnt": 2}])
        tx_ctx = MagicMock()
        tx_ctx.__aenter__ = AsyncMock(return_value=None)
        tx_ctx.__aexit__ = AsyncMock(return_value=None)
        conn.transaction.return_value = tx_ctx
        acq_ctx = MagicMock()
        acq_ctx.__aenter__ = AsyncMock(return_value=conn)
        acq_ctx.__aexit__ = AsyncMock(return_value=None)

        pool = MagicMock()
        pool.acquire.return_value = acq_ctx
        pool.fetch = AsyncMock(
            return_value=[{"id": 7, "guild_id": 1, "user_id": 42, "moderator_id": 99, "reason": "flood", "created_at": "2026-12-13T00:00:00Z"}]
        )
        pool.fetchrow = AsyncMock(
            return_value={"id": 7, "guild_id": 1, "user_id": 42, "moderator_id": 99, "reason": "flood", "created_at": "2026-12-13T00:00:00Z"}
        )
        pg._pool = pool

        warn_id, total = await pg.add_warn(1, 42, 99, "flood")
        self.assertEqual((warn_id, total), (7, 2))

        warns = await pg.get_warns(1, 42)
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]["reason"], "flood")

        deleted = await pg.delete_warn(1, 7)
        self.assertIsNotNone(deleted)
        assert deleted is not None
        self.assertEqual(deleted["id"], 7)

    async def test_backup_db_returns_postgres_notice(self) -> None:
        from kira.cogs.setup import Setup

        bot = MagicMock()
        bot.is_owner = AsyncMock(return_value=True)
        bot.db = SharedPostgres("postgresql://fake/db")
        cog = Setup(bot)

        interaction = MagicMock(spec=discord.Interaction)
        interaction.user = MagicMock()
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        await cog.backup_db.callback(cog, interaction)
        interaction.followup.send.assert_awaited_once()
        sent_embed = interaction.followup.send.await_args.kwargs["embed"]
        self.assertIn("postgresql", sent_embed.description.lower())

    async def test_connect_uses_neon_pooler_safe_options(self) -> None:
        from unittest.mock import patch

        pg = SharedPostgres("postgresql://fake-pooler.neon.tech/db")
        fake_pool = MagicMock()
        with (
            patch("kira.db.shared_pg.asyncpg.create_pool", new=AsyncMock(return_value=fake_pool)) as create_pool,
            patch.object(pg, "ensure_kira_schema", new=AsyncMock()),
        ):
            await pg.connect()

        create_pool.assert_awaited_once()
        kwargs = create_pool.await_args.kwargs
        self.assertEqual(kwargs["min_size"], 0)
        self.assertEqual(kwargs["statement_cache_size"], 0)
        self.assertEqual(kwargs["max_inactive_connection_lifetime"], 240.0)

    async def test_get_user_achievements_returns_rows_and_handles_missing_table(self) -> None:
        import asyncpg

        pg = SharedPostgres("postgresql://fake/db")
        pool = MagicMock()
        pool.fetch = AsyncMock(
            return_value=[
                {"achievement_id": "first_daily", "unlocked_at": "2026-12-13T00:00:00Z"},
                {"achievement_id": "married_life", "unlocked_at": "2026-12-14T00:00:00Z"},
            ]
        )
        pg._pool = pool

        rows = await pg.get_user_achievements(1, 42)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["achievement_id"], "first_daily")
        self.assertEqual(rows[1]["achievement_id"], "married_life")

        pool.fetch = AsyncMock(side_effect=asyncpg.UndefinedTableError("relation does not exist"))
        self.assertEqual(await pg.get_user_achievements(1, 42), [])

    async def test_profile_achievement_name_resolution_and_combination(self) -> None:
        from kira.cogs.profile import _combine_profile_badges, _resolve_achievement_name

        self.assertEqual(_resolve_achievement_name("married_life"), "laço eterno")
        self.assertEqual(_resolve_achievement_name("first_daily"), "rotina diária")
        self.assertEqual(_resolve_achievement_name("future_secret_badge"), "future secret badge")

        combined = _combine_profile_badges(
            [{"name": "fundador"}, {"name": "rotina diária"}],
            [
                {"achievement_id": "first_daily"},
                {"achievement_id": "married_life"},
            ],
        )
        self.assertEqual(combined, ["fundador", "rotina diária", "laço eterno"])



