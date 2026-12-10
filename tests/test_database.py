from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database.db import Database


def _table_info(db_path: Path, table: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(f"PRAGMA table_info({table})").fetchall()
    finally:
        conn.close()


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(r[0]) for r in rows}
    finally:
        conn.close()


class TestDatabaseMigrations(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_database_schema_and_no_wal_or_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fresh.db"
            db = Database(db_path)
            await db.init_db()
            try:
                assert db.conn is not None
                async with db.conn.execute("PRAGMA journal_mode") as cur:
                    mode_row = await cur.fetchone()
                self.assertIsNotNone(mode_row)
                self.assertNotEqual(str(mode_row[0]).lower(), "wal")

                await db.upsert_guild_config(100, canal_logs=10, staff_role_ids=[1, 2])
                row = await db.get_guild_config(100)
                self.assertIsNotNone(row)
                assert row is not None
                self.assertEqual(row["canal_logs"], 10)
                self.assertEqual(db.parse_staff_roles(row["staff_role_ids"]), [1, 2])
            finally:
                await db.close()

            self.assertEqual(
                _table_names(db_path),
                {"warns", "guild_config", "user_xp", "user_profiles", "user_badges"},
            )
            self.assertEqual(len(_table_info(db_path, "guild_config")), 16)
            backups = list(Path(tmp).glob("*.pre-migration-*.db"))
            self.assertEqual(backups, [])

    async def test_legacy_english_schema_migrates_with_verified_backup_and_equivalent_schema(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fresh_path = Path(tmp) / "fresh.db"
            fresh_db = Database(fresh_path)
            await fresh_db.init_db()
            await fresh_db.close()

            legacy_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(legacy_path)
            conn.executescript(
                """
                CREATE TABLE warns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER,
                    user_id INTEGER,
                    moderator_id INTEGER,
                    reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE guild_config (
                    guild_id INTEGER PRIMARY KEY,
                    log_channel_id INTEGER,
                    ticket_category_id INTEGER,
                    staff_role_id INTEGER,
                    welcome_channel_id INTEGER,
                    leave_channel_id INTEGER,
                    punishments_channel_id INTEGER
                );
                INSERT INTO guild_config VALUES (1, 101, 102, 103, 104, 105, 106);
                INSERT INTO warns (guild_id, user_id, moderator_id, reason)
                VALUES (1, 500, 600, 'spam');
                """
            )
            conn.commit()
            conn.close()

            db = Database(legacy_path)
            await db.init_db()
            try:
                cfg = await db.get_guild_config(1)
                self.assertIsNotNone(cfg)
                assert cfg is not None
                self.assertEqual(cfg["canal_logs"], 101)
                self.assertEqual(cfg["categoria_tickets"], 102)
                self.assertEqual(db.parse_staff_roles(cfg["staff_role_ids"]), [103])
                self.assertEqual(cfg["canal_entrada"], 104)
                self.assertEqual(cfg["canal_saida"], 105)
                self.assertEqual(cfg["canal_punicoes"], 106)
                self.assertIsNone(cfg["canal_levelup"])
                self.assertEqual(cfg["automod_anti_invite"], 0)
                self.assertEqual(cfg["automod_anti_flood"], 0)
                self.assertEqual(cfg["warn_escalation_enabled"], 0)

                warns = await db.get_warns(1, 500)
                self.assertEqual(len(warns), 1)
                self.assertEqual(warns[0]["reason"], "spam")
            finally:
                await db.close()

            # Fresh and migrated schemas must be identical
            self.assertEqual(
                _table_info(legacy_path, "guild_config"),
                _table_info(fresh_path, "guild_config"),
            )

            # Verify pre-migration backup integrity & original data preservation
            backups = list(Path(tmp).glob("legacy.pre-migration-*.db"))
            self.assertEqual(len(backups), 1)
            bk_conn = sqlite3.connect(backups[0])
            try:
                self.assertEqual(
                    bk_conn.execute("PRAGMA integrity_check").fetchall(),
                    [("ok",)],
                )
                bk_cols = [r[1] for r in bk_conn.execute("PRAGMA table_info(guild_config)").fetchall()]
                self.assertIn("log_channel_id", bk_cols)
                self.assertEqual(
                    bk_conn.execute("SELECT guild_id, log_channel_id, staff_role_id FROM guild_config").fetchall(),
                    [(1, 101, 103)],
                )
                self.assertEqual(
                    bk_conn.execute("SELECT COUNT(*) FROM warns").fetchone()[0],
                    1,
                )
            finally:
                bk_conn.close()

    async def test_hybrid_schema_preserves_all_modern_and_legacy_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hybrid.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE guild_config (
                    guild_id INTEGER PRIMARY KEY,
                    canal_logs INTEGER,
                    log_channel_id INTEGER,
                    cargo_staff INTEGER,
                    staff_role_ids TEXT DEFAULT '[]',
                    canal_armadilha INTEGER,
                    cargo_recrutados INTEGER,
                    cargo_aprendiz INTEGER,
                    cargo_samurai INTEGER,
                    rank_role_ids TEXT DEFAULT '{}',
                    canal_levelup INTEGER,
                    automod_anti_invite INTEGER DEFAULT 0,
                    automod_anti_flood INTEGER DEFAULT 0,
                    warn_escalation_enabled INTEGER DEFAULT 0
                );
                INSERT INTO guild_config VALUES (
                    10, 201, 999, 301, '[401, 402]', 501, 601, 602, 603,
                    '{"imperador": 701}', 801, 1, 1, 1
                );
                INSERT INTO guild_config VALUES (
                    20, NULL, 202, 302, '[]', NULL, 611, 612, 613,
                    '{}', 802, 0, 1, 0
                );
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            await db.init_db()
            try:
                g10 = await db.get_guild_config(10)
                g20 = await db.get_guild_config(20)
                assert g10 is not None and g20 is not None

                # Guild 10: prefers modern canal_logs & populated staff_role_ids, keeps all modern fields
                self.assertEqual(g10["canal_logs"], 201)
                self.assertEqual(db.parse_staff_roles(g10["staff_role_ids"]), [401, 402])
                self.assertEqual(g10["canal_armadilha"], 501)
                self.assertEqual(g10["cargo_recrutados"], 601)
                self.assertEqual(g10["cargo_aprendiz"], 602)
                self.assertEqual(g10["cargo_samurai"], 603)
                self.assertEqual(db.parse_rank_roles(g10["rank_role_ids"]), {"imperador": 701})
                self.assertEqual(g10["canal_levelup"], 801)
                self.assertEqual(g10["automod_anti_invite"], 1)
                self.assertEqual(g10["automod_anti_flood"], 1)
                self.assertEqual(g10["warn_escalation_enabled"], 1)

                # Guild 20: falls back to log_channel_id and rescues cargo_staff when staff_role_ids is '[]'
                self.assertEqual(g20["canal_logs"], 202)
                self.assertEqual(db.parse_staff_roles(g20["staff_role_ids"]), [302])
                self.assertEqual(g20["cargo_recrutados"], 611)
                self.assertEqual(g20["canal_levelup"], 802)
                self.assertEqual(g20["automod_anti_flood"], 1)
            finally:
                await db.close()

    async def test_canal_analise_divisao_removed_without_drop_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "analise.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE guild_config (
                    guild_id INTEGER PRIMARY KEY,
                    canal_logs INTEGER,
                    staff_role_ids TEXT DEFAULT '[]',
                    canal_analise_divisao INTEGER,
                    cargo_recrutados INTEGER
                );
                INSERT INTO guild_config VALUES (7, 70, '[71]', 79, 72);
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            await db.init_db()
            try:
                cfg = await db.get_guild_config(7)
                assert cfg is not None
                self.assertEqual(cfg["canal_logs"], 70)
                self.assertEqual(db.parse_staff_roles(cfg["staff_role_ids"]), [71])
                self.assertEqual(cfg["cargo_recrutados"], 72)
            finally:
                await db.close()

            cols = [r[1] for r in _table_info(db_path, "guild_config")]
            self.assertNotIn("canal_analise_divisao", cols)
            self.assertEqual(len(cols), 16)

    async def test_eleven_column_schema_incremental_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v3.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE warns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER,
                    user_id INTEGER,
                    moderator_id INTEGER,
                    reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE guild_config (
                    guild_id INTEGER PRIMARY KEY,
                    canal_logs INTEGER,
                    categoria_tickets INTEGER,
                    staff_role_ids TEXT DEFAULT '[]',
                    canal_entrada INTEGER,
                    canal_saida INTEGER,
                    canal_punicoes INTEGER,
                    canal_armadilha INTEGER,
                    cargo_recrutados INTEGER,
                    cargo_aprendiz INTEGER,
                    cargo_samurai INTEGER
                );
                INSERT INTO guild_config VALUES (42, 1, 2, '[3]', 4, 5, 6, 7, 8, 9, 10);
                INSERT INTO warns (guild_id, user_id, moderator_id, reason)
                VALUES (42, 99, 100, 'rule 1');
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            await db.init_db()
            try:
                cfg = await db.get_guild_config(42)
                assert cfg is not None
                self.assertEqual(cfg["canal_logs"], 1)
                self.assertEqual(cfg["cargo_samurai"], 10)
                self.assertEqual(cfg["rank_role_ids"], "{}")
                self.assertIsNone(cfg["canal_levelup"])
                self.assertEqual(cfg["automod_anti_invite"], 0)
                self.assertEqual(len(await db.get_warns(42, 99)), 1)
            finally:
                await db.close()

            self.assertEqual(
                _table_names(db_path),
                {"warns", "guild_config", "user_xp", "user_profiles", "user_badges"},
            )

    async def test_backup_never_overwrites_existing_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE guild_config (guild_id INTEGER PRIMARY KEY, log_channel_id INTEGER)"
            )
            conn.execute("INSERT INTO guild_config VALUES (1, 11)")
            conn.commit()
            conn.close()

            fixed_ts = "20260101T000000Z"
            existing_backup = Path(tmp) / f"bot.pre-migration-{fixed_ts}.db"
            existing_backup.write_bytes(b"pre-existing-backup-sentinel")

            db = Database(db_path)
            with patch("database.db.datetime") as mock_dt:
                mock_dt.now.return_value.strftime.return_value = fixed_ts
                await db.init_db()
            await db.close()

            # Original backup untouched, new suffixed backup created
            self.assertEqual(existing_backup.read_bytes(), b"pre-existing-backup-sentinel")
            second_backup = Path(tmp) / f"bot.pre-migration-{fixed_ts}-1.db"
            self.assertTrue(second_backup.exists())

    async def test_backup_failure_aborts_before_modifying_original_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE guild_config (guild_id INTEGER PRIMARY KEY, log_channel_id INTEGER)"
            )
            conn.execute("INSERT INTO guild_config VALUES (1, 11)")
            conn.commit()
            conn.close()

            db = Database(db_path)
            with patch(
                "database.db.aiosqlite.Connection.backup",
                side_effect=OSError("simulated disk full"),
            ):
                with self.assertRaises(OSError):
                    await db.init_db()
            await db.close()

            # Original legacy table must be completely untouched and no partial backup left
            cols = [r[1] for r in _table_info(db_path, "guild_config")]
            self.assertEqual(cols, ["guild_id", "log_channel_id"])
            self.assertEqual(list(Path(tmp).glob("*.pre-migration-*.db")), [])

    async def test_backup_verification_failure_aborts_before_modifying_original_db(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bot.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE guild_config (guild_id INTEGER PRIMARY KEY, log_channel_id INTEGER)"
            )
            conn.execute("INSERT INTO guild_config VALUES (1, 11)")
            conn.commit()
            conn.close()

            db = Database(db_path)
            orig_collect = db._collect_db_snapshot_stats
            call_count = 0

            async def mismatched_stats(c):
                nonlocal call_count
                call_count += 1
                tables, gc_cols, counts = await orig_collect(c)
                if call_count == 2:
                    # Simulate row-count divergence in backup verification
                    counts["guild_config"] = 0
                return tables, gc_cols, counts

            with patch.object(db, "_collect_db_snapshot_stats", side_effect=mismatched_stats):
                with self.assertRaises(RuntimeError):
                    await db.init_db()
            await db.close()

            # Original DB must remain untouched and invalid backup cleaned up
            cols = [r[1] for r in _table_info(db_path, "guild_config")]
            self.assertEqual(cols, ["guild_id", "log_channel_id"])
            self.assertEqual(list(Path(tmp).glob("*.pre-migration-*.db")), [])

    async def test_transactional_rollback_on_mid_migration_failure_and_safe_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rollback.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE guild_config (
                    guild_id INTEGER PRIMARY KEY,
                    log_channel_id INTEGER,
                    staff_role_id INTEGER
                );
                INSERT INTO guild_config VALUES (55, 550, 551);
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            original_rebuild = db._rebuild_guild_config_table

            async def failing_rebuild(existing_columns: set[str]) -> None:
                assert db.conn is not None
                orig_execute = db.conn.execute

                async def intercept_execute(sql: str, parameters=None):
                    if "RENAME TO guild_config" in sql:
                        raise RuntimeError("simulated mid-migration crash")
                    if parameters is None:
                        return await orig_execute(sql)
                    return await orig_execute(sql, parameters)

                with patch.object(db.conn, "execute", side_effect=intercept_execute):
                    await original_rebuild(existing_columns)

            with patch.object(db, "_rebuild_guild_config_table", side_effect=failing_rebuild):
                with self.assertRaises(RuntimeError):
                    await db.init_db()
            await db.close()

            # Verify full rollback on disk: original legacy table intact, no guild_config_new
            self.assertNotIn("guild_config_new", _table_names(db_path))
            self.assertEqual(
                [r[1] for r in _table_info(db_path, "guild_config")],
                ["guild_id", "log_channel_id", "staff_role_id"],
            )
            verify_conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(
                    verify_conn.execute("SELECT * FROM guild_config").fetchall(),
                    [(55, 550, 551)],
                )
            finally:
                verify_conn.close()

            # Pre-migration backup from the first attempt is retained (never deleted)
            backups_after_fail = list(Path(tmp).glob("rollback.pre-migration-*.db"))
            self.assertEqual(len(backups_after_fail), 1)

            # Safe retry succeeds cleanly
            retry_db = Database(db_path)
            await retry_db.init_db()
            try:
                cfg = await retry_db.get_guild_config(55)
                assert cfg is not None
                self.assertEqual(cfg["canal_logs"], 550)
                self.assertEqual(retry_db.parse_staff_roles(cfg["staff_role_ids"]), [551])
            finally:
                await retry_db.close()

    async def test_recovers_from_orphaned_guild_config_new_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "orphan.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE guild_config (
                    guild_id INTEGER PRIMARY KEY,
                    cargo_staff INTEGER
                );
                CREATE TABLE guild_config_new (guild_id INTEGER PRIMARY KEY);
                INSERT INTO guild_config VALUES (9, 900);
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            await db.init_db()
            await db.add_warn(9, 1, 2, "warn1")
            await db.upsert_user_xp(9, 1, xp=50, level=1, messages_delta=3)
            await db.upsert_user_profile(9, 1, bio="hi", accent_color="#112233", banner_url="")
            await db.add_user_badge(9, 1, "veterano", 2)
            await db.close()

            backups_first = list(Path(tmp).glob("orphan.pre-migration-*.db"))
            self.assertEqual(len(backups_first), 1)

            # Repeated startups must be idempotent and create no extra backups
            for _ in range(2):
                again = Database(db_path)
                await again.init_db()
                cfg = await again.get_guild_config(9)
                assert cfg is not None
                self.assertEqual(again.parse_staff_roles(cfg["staff_role_ids"]), [900])
                self.assertEqual(len(await again.get_warns(9, 1)), 1)
                xp_row = await again.get_user_xp(9, 1)
                assert xp_row is not None
                self.assertEqual((xp_row["xp"], xp_row["level"]), (50, 1))
                self.assertEqual(len(await again.get_user_badges(9, 1)), 1)
                await again.close()

            self.assertEqual(len(list(Path(tmp).glob("orphan.pre-migration-*.db"))), 1)


class TestOnlineVerifiedBackup(unittest.IsolatedAsyncioTestCase):
    async def test_create_verified_backup_produces_intact_snapshot_and_refuses_overwrite(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "live.db"
            snap_path = Path(tmp) / "snapshot.db"

            db = Database(db_path)
            await db.init_db()
            try:
                await db.upsert_guild_config(1, canal_logs=100)
                await db.add_warn(1, 200, 300, "test warn")
                await db.upsert_user_xp(1, 200, xp=40, level=2, messages_delta=5)

                result = await db.create_verified_backup(snap_path)
                self.assertEqual(result, snap_path)
                self.assertTrue(snap_path.exists())

                # Refuses to overwrite an existing backup file
                with self.assertRaises(FileExistsError):
                    await db.create_verified_backup(snap_path)
            finally:
                await db.close()

            conn = sqlite3.connect(snap_path)
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(
                    conn.execute("SELECT canal_logs FROM guild_config WHERE guild_id = 1").fetchone()[0],
                    100,
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM warns").fetchone()[0],
                    1,
                )
                self.assertEqual(
                    conn.execute("SELECT xp, level FROM user_xp WHERE user_id = 200").fetchone(),
                    (40, 2),
                )
            finally:
                conn.close()

    async def test_create_verified_backup_under_concurrent_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent.db"
            snap_path = Path(tmp) / "snapshot.db"

            db = Database(db_path)
            await db.init_db()
            try:
                await db.upsert_guild_config(1, canal_logs=10)

                async def writer_loop() -> None:
                    for i in range(20):
                        await db.upsert_user_xp(1, 1000 + i, xp=i * 10, level=i, messages_delta=1)
                        await db.add_warn(1, 2000 + i, 999, f"warn {i}")

                # Run concurrent writes alongside create_verified_backup()
                _, result_path = await asyncio.gather(
                    writer_loop(),
                    db.create_verified_backup(snap_path),
                )
                self.assertEqual(result_path, snap_path)
            finally:
                await db.close()

            # Snapshot must be internally consistent with valid schema and non-negative counts
            conn = sqlite3.connect(snap_path)
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                self.assertEqual(
                    tables,
                    {"warns", "guild_config", "user_xp", "user_profiles", "user_badges"},
                )
                self.assertGreaterEqual(
                    conn.execute("SELECT COUNT(*) FROM user_xp").fetchone()[0], 0
                )
                self.assertEqual(
                    conn.execute("SELECT canal_logs FROM guild_config WHERE guild_id = 1").fetchone()[0],
                    10,
                )
            finally:
                conn.close()

    async def test_create_verified_backup_cleans_up_partial_file_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "live.db"
            snap_path = Path(tmp) / "failed.db"

            db = Database(db_path)
            await db.init_db()
            try:
                with patch(
                    "database.db.aiosqlite.Connection.backup",
                    side_effect=OSError("disk full"),
                ):
                    with self.assertRaises(OSError):
                        await db.create_verified_backup(snap_path)
                self.assertFalse(snap_path.exists())
            finally:
                await db.close()


if __name__ == "__main__":
    unittest.main()
