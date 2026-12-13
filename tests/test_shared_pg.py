from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.leveling import Leveling
from database.shared_pg import SharedPostgres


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
