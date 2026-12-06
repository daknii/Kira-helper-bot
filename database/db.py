from __future__ import annotations

import json
from pathlib import Path
import aiosqlite


class Database:
    """Gerenciador assíncrono do banco de dados SQLite usando aiosqlite."""

    def __init__(self, db_path: str | Path = "bot.db") -> None:
        self.db_path = Path(db_path)
        self.conn: aiosqlite.Connection | None = None

    @staticmethod
    def parse_staff_roles(raw: str | None) -> list[int]:
        """Converte a coluna JSON staff_role_ids em uma lista de IDs inteiros."""
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, list):
            return []
        result: list[int] = []
        for item in data:
            try:
                role_id = int(item)
            except (TypeError, ValueError):
                continue
            if role_id not in result:
                result.append(role_id)
        return result

    @staticmethod
    def parse_rank_roles(raw: str | None) -> dict[str, int]:
        """Converte a coluna JSON rank_role_ids em um dicionário {chave_patente: role_id}."""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        result: dict[str, int] = {}
        for key, value in data.items():
            if not isinstance(key, str):
                continue
            try:
                role_id = int(value)
            except (TypeError, ValueError):
                continue
            result[key.strip().lower()] = role_id
        return result

    async def init_db(self) -> None:
        """Abre a conexão com o SQLite e cria as tabelas necessárias."""
        self.conn = await aiosqlite.connect(self.db_path)
        self.conn.row_factory = aiosqlite.Row

        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS warns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER,
                user_id INTEGER,
                moderator_id INTEGER,
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS guild_config (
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
                cargo_samurai INTEGER,
                rank_role_ids TEXT DEFAULT '{}',
                canal_levelup INTEGER,
                automod_anti_invite INTEGER DEFAULT 0,
                automod_anti_flood INTEGER DEFAULT 0,
                warn_escalation_enabled INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS user_xp (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                xp INTEGER NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 0,
                messages INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS user_profiles (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                bio TEXT DEFAULT '',
                accent_color TEXT DEFAULT '',
                banner_url TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS user_badges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                granted_by INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(guild_id, user_id, name)
            );
            """
        )

        # Migração segura de esquemas antigos (cargo_staff único ou colunas em inglês)
        async with self.conn.execute("PRAGMA table_info(guild_config)") as cursor:
            existing_columns = {row["name"] for row in await cursor.fetchall()}

        legacy_columns = {
            "log_channel_id",
            "ticket_category_id",
            "staff_role_id",
            "cargo_staff",
            "welcome_channel_id",
            "leave_channel_id",
            "punishments_channel_id",
        }

        if existing_columns & legacy_columns:
            channel_map = {
                "canal_logs": "log_channel_id",
                "categoria_tickets": "ticket_category_id",
                "canal_entrada": "welcome_channel_id",
                "canal_saida": "leave_channel_id",
                "canal_punicoes": "punishments_channel_id",
                "canal_armadilha": None,
            }

            select_exprs = ["guild_id"]
            for new_col, old_col in channel_map.items():
                if new_col in existing_columns and old_col and old_col in existing_columns:
                    select_exprs.append(f"COALESCE({new_col}, {old_col}) AS {new_col}")
                elif new_col in existing_columns:
                    select_exprs.append(new_col)
                elif old_col and old_col in existing_columns:
                    select_exprs.append(f"{old_col} AS {new_col}")
                else:
                    select_exprs.append(f"NULL AS {new_col}")

            # Converte cargo_staff / staff_role_id único para lista JSON em staff_role_ids
            if "staff_role_ids" in existing_columns:
                staff_expr = "COALESCE(staff_role_ids, '[]')"
            elif "cargo_staff" in existing_columns and "staff_role_id" in existing_columns:
                staff_expr = (
                    "CASE WHEN COALESCE(cargo_staff, staff_role_id) IS NOT NULL "
                    "THEN '[' || COALESCE(cargo_staff, staff_role_id) || ']' ELSE '[]' END"
                )
            elif "cargo_staff" in existing_columns:
                staff_expr = (
                    "CASE WHEN cargo_staff IS NOT NULL "
                    "THEN '[' || cargo_staff || ']' ELSE '[]' END"
                )
            elif "staff_role_id" in existing_columns:
                staff_expr = (
                    "CASE WHEN staff_role_id IS NOT NULL "
                    "THEN '[' || staff_role_id || ']' ELSE '[]' END"
                )
            else:
                staff_expr = "'[]'"

            select_exprs.append(f"{staff_expr} AS staff_role_ids")

            await self.conn.executescript(
                f"""
                CREATE TABLE guild_config_new (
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
                    cargo_samurai INTEGER,
                    rank_role_ids TEXT DEFAULT '{{}}'
                );
                INSERT INTO guild_config_new (
                    guild_id,
                    canal_logs,
                    categoria_tickets,
                    canal_entrada,
                    canal_saida,
                    canal_punicoes,
                    canal_armadilha,
                    staff_role_ids
                )
                SELECT {", ".join(select_exprs)} FROM guild_config;
                DROP TABLE guild_config;
                ALTER TABLE guild_config_new RENAME TO guild_config;
                """
            )
        else:
            expected_columns = {
                "canal_logs": "INTEGER",
                "categoria_tickets": "INTEGER",
                "staff_role_ids": "TEXT DEFAULT '[]'",
                "canal_entrada": "INTEGER",
                "canal_saida": "INTEGER",
                "canal_punicoes": "INTEGER",
                "canal_armadilha": "INTEGER",
                "cargo_recrutados": "INTEGER",
                "cargo_aprendiz": "INTEGER",
                "cargo_samurai": "INTEGER",
                "rank_role_ids": "TEXT DEFAULT '{}'",
                "canal_levelup": "INTEGER",
                "automod_anti_invite": "INTEGER DEFAULT 0",
                "automod_anti_flood": "INTEGER DEFAULT 0",
                "warn_escalation_enabled": "INTEGER DEFAULT 0",
            }
            for col, col_type in expected_columns.items():
                if col not in existing_columns:
                    await self.conn.execute(
                        f"ALTER TABLE guild_config ADD COLUMN {col} {col_type}"
                    )

            if "canal_analise_divisao" in existing_columns:
                await self.conn.execute(
                    "ALTER TABLE guild_config DROP COLUMN canal_analise_divisao"
                )

        await self.conn.commit()

    async def get_guild_config(self, guild_id: int) -> aiosqlite.Row | None:
        """Retorna a configuração salva do servidor, se existir."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT
                guild_id,
                canal_logs,
                categoria_tickets,
                staff_role_ids,
                canal_entrada,
                canal_saida,
                canal_punicoes,
                canal_armadilha,
                cargo_recrutados,
                cargo_aprendiz,
                cargo_samurai,
                rank_role_ids,
                canal_levelup,
                automod_anti_invite,
                automod_anti_flood,
                warn_escalation_enabled
            FROM guild_config
            WHERE guild_id = ?
            """,
            (guild_id,),
        ) as cursor:
            return await cursor.fetchone()

    async def upsert_guild_config(
        self,
        guild_id: int,
        *,
        canal_logs: int | None = None,
        categoria_tickets: int | None = None,
        staff_role_ids: list[int] | None = None,
        canal_entrada: int | None = None,
        canal_saida: int | None = None,
        canal_punicoes: int | None = None,
        canal_armadilha: int | None = None,
        canal_levelup: int | None = None,
    ) -> aiosqlite.Row:
        """Salva ou atualiza parcialmente a configuração do servidor."""
        assert self.conn is not None

        serialized_staff: str | None = None
        if staff_role_ids is not None:
            unique_ids = list(dict.fromkeys(int(r) for r in staff_role_ids))
            serialized_staff = json.dumps(unique_ids)

        await self.conn.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                canal_logs,
                categoria_tickets,
                staff_role_ids,
                canal_entrada,
                canal_saida,
                canal_punicoes,
                canal_armadilha,
                canal_levelup
            )
            VALUES (?, ?, ?, COALESCE(?, '[]'), ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                canal_logs = COALESCE(excluded.canal_logs, guild_config.canal_logs),
                categoria_tickets = COALESCE(excluded.categoria_tickets, guild_config.categoria_tickets),
                staff_role_ids = CASE
                    WHEN ? IS NOT NULL THEN ?
                    ELSE COALESCE(guild_config.staff_role_ids, '[]')
                END,
                canal_entrada = COALESCE(excluded.canal_entrada, guild_config.canal_entrada),
                canal_saida = COALESCE(excluded.canal_saida, guild_config.canal_saida),
                canal_punicoes = COALESCE(excluded.canal_punicoes, guild_config.canal_punicoes),
                canal_armadilha = COALESCE(excluded.canal_armadilha, guild_config.canal_armadilha),
                canal_levelup = COALESCE(excluded.canal_levelup, guild_config.canal_levelup)
            """,
            (
                guild_id,
                canal_logs,
                categoria_tickets,
                serialized_staff,
                canal_entrada,
                canal_saida,
                canal_punicoes,
                canal_armadilha,
                canal_levelup,
                serialized_staff,
                serialized_staff,
            ),
        )
        await self.conn.commit()
        row = await self.get_guild_config(guild_id)
        assert row is not None
        return row

    async def clear_trap_channel(self, guild_id: int) -> None:
        """Remove o canal armadilha configurado para o servidor."""
        assert self.conn is not None
        await self.conn.execute(
            """
            UPDATE guild_config
            SET canal_armadilha = NULL
            WHERE guild_id = ?
            """,
            (guild_id,),
        )
        await self.conn.commit()

    async def set_division_roles(
        self,
        guild_id: int,
        *,
        cargo_recrutados: int,
        cargo_aprendiz: int,
        cargo_samurai: int | None = None,
    ) -> aiosqlite.Row:
        """Salva os cargos usados no painel de testes de divisão."""
        assert self.conn is not None
        await self.conn.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                cargo_recrutados,
                cargo_aprendiz,
                cargo_samurai
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                cargo_recrutados = excluded.cargo_recrutados,
                cargo_aprendiz = excluded.cargo_aprendiz,
                cargo_samurai = excluded.cargo_samurai
            """,
            (guild_id, cargo_recrutados, cargo_aprendiz, cargo_samurai),
        )
        await self.conn.commit()
        row = await self.get_guild_config(guild_id)
        assert row is not None
        return row

    async def get_rank_roles(self, guild_id: int) -> dict[str, int]:
        """Retorna o mapa {chave_patente: role_id} configurado para o servidor."""
        config = await self.get_guild_config(guild_id)
        if not config:
            return {}
        return self.parse_rank_roles(config["rank_role_ids"])

    async def upsert_rank_roles(
        self,
        guild_id: int,
        updates: dict[str, int],
    ) -> dict[str, int]:
        """Atualiza parcialmente o mapa de cargos de patentes do servidor."""
        assert self.conn is not None
        current = await self.get_rank_roles(guild_id)
        for key, role_id in updates.items():
            current[key.strip().lower()] = int(role_id)

        serialized = json.dumps(current)
        await self.conn.execute(
            """
            INSERT INTO guild_config (guild_id, rank_role_ids)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                rank_role_ids = excluded.rank_role_ids
            """,
            (guild_id, serialized),
        )
        await self.conn.commit()
        return current

    async def get_staff_roles(self, guild_id: int) -> list[int]:
        """Retorna a lista de IDs de cargos de staff configurados para o servidor."""
        config = await self.get_guild_config(guild_id)
        if not config:
            return []
        return self.parse_staff_roles(config["staff_role_ids"])

    async def add_staff_role(self, guild_id: int, role_id: int) -> list[int]:
        """Adiciona um cargo à lista de staff do servidor e retorna a lista atualizada."""
        roles = await self.get_staff_roles(guild_id)
        if role_id not in roles:
            roles.append(role_id)
        await self.upsert_guild_config(guild_id, staff_role_ids=roles)
        return roles

    async def remove_staff_role(self, guild_id: int, role_id: int) -> tuple[bool, list[int]]:
        """Remove um cargo da lista de staff e retorna (removido, lista_atualizada)."""
        roles = await self.get_staff_roles(guild_id)
        if role_id not in roles:
            return False, roles
        roles.remove(role_id)
        await self.upsert_guild_config(guild_id, staff_role_ids=roles)
        return True, roles

    async def add_warn(
        self,
        guild_id: int,
        user_id: int,
        moderator_id: int,
        reason: str,
    ) -> tuple[int, int]:
        """Registra uma advertência e retorna (warn_id, total_warns)."""
        assert self.conn is not None
        cursor = await self.conn.execute(
            """
            INSERT INTO warns (guild_id, user_id, moderator_id, reason)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, user_id, moderator_id, reason),
        )
        warn_id = cursor.lastrowid
        await self.conn.commit()

        async with self.conn.execute(
            "SELECT COUNT(*) FROM warns WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ) as count_cursor:
            row = await count_cursor.fetchone()
            total = int(row[0]) if row else 1

        assert warn_id is not None
        return int(warn_id), total

    async def get_warns(self, guild_id: int, user_id: int) -> list[aiosqlite.Row]:
        """Retorna todas as advertências de um usuário no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, moderator_id, reason, created_at
            FROM warns
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id DESC
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
            return list(rows)

    async def delete_warn(self, guild_id: int, warn_id: int) -> aiosqlite.Row | None:
        """Remove uma advertência específica pelo ID e retorna o registro removido."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, moderator_id, reason, created_at
            FROM warns
            WHERE guild_id = ? AND id = ?
            """,
            (guild_id, warn_id),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return None

        await self.conn.execute(
            "DELETE FROM warns WHERE guild_id = ? AND id = ?",
            (guild_id, warn_id),
        )
        await self.conn.commit()
        return row

    async def get_user_profile(
        self, guild_id: int, user_id: int
    ) -> aiosqlite.Row | None:
        """Retorna as personalizações de perfil de um membro no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, bio, accent_color, banner_url, updated_at
            FROM user_profiles
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ) as cursor:
            return await cursor.fetchone()

    async def upsert_user_profile(
        self,
        guild_id: int,
        user_id: int,
        *,
        bio: str,
        accent_color: str,
        banner_url: str,
    ) -> aiosqlite.Row:
        """Cria ou atualiza o perfil personalizado de um membro."""
        assert self.conn is not None
        await self.conn.execute(
            """
            INSERT INTO user_profiles (
                guild_id, user_id, bio, accent_color, banner_url, updated_at
            )
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                bio = excluded.bio,
                accent_color = excluded.accent_color,
                banner_url = excluded.banner_url,
                updated_at = CURRENT_TIMESTAMP
            """,
            (guild_id, user_id, bio, accent_color, banner_url),
        )
        await self.conn.commit()
        row = await self.get_user_profile(guild_id, user_id)
        assert row is not None
        return row

    async def get_user_badges(
        self, guild_id: int, user_id: int
    ) -> list[aiosqlite.Row]:
        """Retorna todas as badges/conquistas de um membro no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT id, guild_id, user_id, name, granted_by, created_at
            FROM user_badges
            WHERE guild_id = ? AND user_id = ?
            ORDER BY id ASC
            """,
            (guild_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
            return list(rows)

    async def add_user_badge(
        self,
        guild_id: int,
        user_id: int,
        name: str,
        granted_by: int,
    ) -> tuple[bool, int]:
        """Adiciona uma badge ao membro e retorna (criada, total_badges)."""
        assert self.conn is not None
        normalized = " ".join(name.strip().lower().split())
        cursor = await self.conn.execute(
            """
            INSERT OR IGNORE INTO user_badges (guild_id, user_id, name, granted_by)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, user_id, normalized, granted_by),
        )
        created = cursor.rowcount > 0
        await self.conn.commit()

        async with self.conn.execute(
            "SELECT COUNT(*) FROM user_badges WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ) as count_cursor:
            row = await count_cursor.fetchone()
            total = int(row[0]) if row else 0

        return created, total

    async def remove_user_badge(
        self, guild_id: int, user_id: int, name: str
    ) -> bool:
        """Remove uma badge específica de um membro pelo nome (case-insensitive)."""
        assert self.conn is not None
        normalized = " ".join(name.strip().lower().split())
        cursor = await self.conn.execute(
            """
            DELETE FROM user_badges
            WHERE guild_id = ? AND user_id = ? AND name = ?
            """,
            (guild_id, user_id, normalized),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def update_automod_config(
        self,
        guild_id: int,
        *,
        anti_invite: bool | None = None,
        anti_flood: bool | None = None,
        warn_escalation: bool | None = None,
    ) -> aiosqlite.Row:
        """Atualiza as flags de auto-moderação e escalonamento de warns."""
        assert self.conn is not None
        ai_val = int(anti_invite) if anti_invite is not None else None
        af_val = int(anti_flood) if anti_flood is not None else None
        we_val = int(warn_escalation) if warn_escalation is not None else None

        await self.conn.execute(
            """
            INSERT INTO guild_config (
                guild_id,
                automod_anti_invite,
                automod_anti_flood,
                warn_escalation_enabled
            )
            VALUES (?, COALESCE(?, 0), COALESCE(?, 0), COALESCE(?, 0))
            ON CONFLICT(guild_id) DO UPDATE SET
                automod_anti_invite = COALESCE(?, guild_config.automod_anti_invite),
                automod_anti_flood = COALESCE(?, guild_config.automod_anti_flood),
                warn_escalation_enabled = COALESCE(?, guild_config.warn_escalation_enabled)
            """,
            (guild_id, ai_val, af_val, we_val, ai_val, af_val, we_val),
        )
        await self.conn.commit()
        row = await self.get_guild_config(guild_id)
        assert row is not None
        return row

    async def get_user_xp(self, guild_id: int, user_id: int) -> aiosqlite.Row | None:
        """Retorna os dados de XP/nível de um membro no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT guild_id, user_id, xp, level, messages, updated_at
            FROM user_xp
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ) as cursor:
            return await cursor.fetchone()

    async def upsert_user_xp(
        self,
        guild_id: int,
        user_id: int,
        *,
        xp: int,
        level: int,
        messages_delta: int = 0,
    ) -> aiosqlite.Row:
        """Cria ou atualiza o registro de XP/nível de um membro."""
        assert self.conn is not None
        await self.conn.execute(
            """
            INSERT INTO user_xp (guild_id, user_id, xp, level, messages, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                xp = excluded.xp,
                level = excluded.level,
                messages = user_xp.messages + ?,
                updated_at = CURRENT_TIMESTAMP
            """,
            (guild_id, user_id, xp, level, max(0, messages_delta), max(0, messages_delta)),
        )
        await self.conn.commit()
        row = await self.get_user_xp(guild_id, user_id)
        assert row is not None
        return row

    async def reset_user_xp(self, guild_id: int, user_id: int) -> bool:
        """Remove o registro de XP de um membro no servidor."""
        assert self.conn is not None
        cursor = await self.conn.execute(
            "DELETE FROM user_xp WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def get_user_rank(self, guild_id: int, user_id: int) -> int | None:
        """Retorna a posição (1-based) do membro no ranking de XP do servidor."""
        assert self.conn is not None
        row = await self.get_user_xp(guild_id, user_id)
        if row is None:
            return None
        async with self.conn.execute(
            """
            SELECT COUNT(*) + 1
            FROM user_xp
            WHERE guild_id = ?
              AND (level > ? OR (level = ? AND xp > ?))
            """,
            (guild_id, row["level"], row["level"], row["xp"]),
        ) as cursor:
            rank_row = await cursor.fetchone()
            return int(rank_row[0]) if rank_row else 1

    async def get_xp_leaderboard(
        self, guild_id: int, limit: int = 10
    ) -> list[aiosqlite.Row]:
        """Retorna o top N membros ordenados por nível e XP no servidor."""
        assert self.conn is not None
        async with self.conn.execute(
            """
            SELECT user_id, xp, level, messages
            FROM user_xp
            WHERE guild_id = ?
            ORDER BY level DESC, xp DESC, updated_at ASC
            LIMIT ?
            """,
            (guild_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return list(rows)

    async def close(self) -> None:
        """Fecha a conexão com o banco de dados."""
        if self.conn is not None:
            await self.conn.close()
            self.conn = None
