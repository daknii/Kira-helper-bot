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

    async def test_sync_from_local_sqlite_migrates_profiles_xp_and_badges(self) -> None:
        local_db = Database(":memory:")
        await local_db.init_db()
        try:
            await local_db.upsert_user_profile(
                1, 42, bio="minha bio", accent_color="#FF0000", banner_url="https://example.com/b.png"
            )
            await local_db.upsert_user_xp(1, 42, xp=50, level=3, messages_delta=12)
            await local_db.add_user_badge(1, 42, "veterano", 99)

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

            p_cnt, x_cnt, b_cnt = await pg.sync_from_local_sqlite(local_db)
            self.assertEqual((p_cnt, x_cnt, b_cnt), (1, 1, 1))
        finally:
            await local_db.close()
